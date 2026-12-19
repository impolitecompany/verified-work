"""Recorded mode: a synthetic calls file (always runs) and the real recorded data (skips when absent)."""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

import pytest
from conftest import MakeService
from fastapi.testclient import TestClient
from vw_client.replay import DEFAULT_CALLS, POOLS, TRUSTED_MODEL, TaskRecord, load_calls

from vw_service.app import create_app
from vw_service.config import Settings
from vw_service.pipeline import RECORDED_ONLY
from vw_service.providers import ProvidersUnavailable, RecordedProviders

POOL = POOLS[3]


def synthetic_providers(tmp_path: Path) -> RecordedProviders:
    """Task 0: everyone says 7. Task 1: the low-cost models all differ, trusted says 1. Task 2: nobody answers."""
    rows = []
    for index, model in enumerate(POOL):
        rows += [
            (model, 0, "work\nANSWER: 7", 1e-5),
            (model, 1, f"ANSWER: {index}", 2e-5),
            (model, 2, "no marker", 3e-5),
        ]
    rows += [
        (TRUSTED_MODEL, 0, "ANSWER: 7", 1e-3),
        (TRUSTED_MODEL, 1, "ANSWER: `1`", 2e-3),
        (TRUSTED_MODEL, 2, "", 3e-3),
    ]
    path = tmp_path / "calls.jsonl"
    path.write_text(
        "\n".join(
            json.dumps({"agent": agent, "task": task, "kind": "solve", "content": content, "error": None, "usd": usd})
            for agent, task, content, usd in rows
        ),
        encoding="utf-8",
    )
    tasks = {
        0: TaskRecord("arith", "What is 3 + 4?", "7"),
        1: TaskRecord("arith", "What is 3 - 2?", "1"),
        2: TaskRecord("trace", "Unanswerable", "x"),
    }
    return RecordedProviders(load_calls(path, (*POOL, TRUSTED_MODEL)), tasks, POOL)


def test_unknown_prompt_in_recorded_mode_is_422(make_service: MakeService, tmp_path: Path) -> None:
    service = make_service(synthetic_providers(tmp_path))
    key_id, _, auth = service.new_key(1_000_000)
    for response in (
        service.client.post("/v1/answers", json={"prompt": "What is 2 + 2?"}, headers=auth),
        service.client.post("/v1/try", json={"prompt": "What is 2 + 2?"}),
        service.client.post("/v1/evaluations", json=[{"prompt": "What is 2 + 2?", "expected": "4"}]),
    ):
        assert response.status_code == 422
        assert response.json()["error"] == {
            "code": "not_a_recorded_example", "message": RECORDED_ONLY, "examples": "/v1/examples",
        }  # fmt: skip
    assert RECORDED_ONLY == "this demo build only answers the recorded example tasks"
    assert service.store.balance(key_id) == 1_000_000
    # The refused trial calls did not use up the address's trial runs.
    ok = service.client.post("/v1/try", json={"prompt": "What is 3 + 4?"})
    assert (
        ok.status_code == 200
        and ok.json()["trial"]["runs_left_today"] == service.settings.trial_runs_per_ip_per_month - 1
    )


def test_recorded_answers_costs_and_examples(make_service: MakeService, tmp_path: Path) -> None:
    service = make_service(synthetic_providers(tmp_path))
    _, _, auth = service.new_key(1_000_000)
    listed = service.client.get("/v1/examples", params={"limit": 2}).json()
    assert listed["total"] == 3 and [e["id"] for e in listed["examples"]] == [0, 1]
    assert listed["examples"][0] == {"id": 0, "task_class": "arith", "prompt": "What is 3 + 4?", "expected": "7"}

    agreed = service.client.post("/v1/answers", json={"prompt": "What is 3 + 4?"}, headers=auth).json()
    assert agreed["status"] == "agreed" and agreed["answer"] == "7"
    assert agreed["model_cost_usd"] == pytest.approx(2e-5)  # two recorded low-cost calls at 1e-5 each
    assert agreed["baseline"]["trusted_model_cost_usd"] == pytest.approx(1e-3)
    assert {p["name"] for p in agreed["providers"]} < set(POOL)

    resolved = service.client.post("/v1/answers", json={"prompt": "What is 3 - 2?"}, headers=auth).json()
    assert resolved["status"] == "resolved" and resolved["answer"] == "1"
    assert resolved["model_cost_usd"] == pytest.approx(2 * 2e-5 + 2e-3)
    paid = [p["name"] for p in resolved["providers"] if p["matched_final"]]
    assert TRUSTED_MODEL in paid and len(paid) in (1, 2)

    nothing = service.client.post("/v1/answers", json={"prompt": "Unanswerable"}, headers=auth).json()
    assert nothing["status"] == "no_answer" and nothing["charged"] == 0 and nothing["answer"] is None


def test_recorded_mode_without_the_calls_file_reports_unavailable(tmp_path: Path) -> None:
    with pytest.raises(ProvidersUnavailable, match="AGENT_ECONOMY_DIR"):
        RecordedProviders.load(tmp_path / "real" / "calls.jsonl")
    present = tmp_path / "calls.jsonl"
    present.write_text("", encoding="utf-8")
    with pytest.raises(ProvidersUnavailable, match="two distinct"):
        RecordedProviders.load(present, low_cost_models=(POOL[0],))
    with pytest.raises(ProvidersUnavailable, match="no recorded calls"):
        RecordedProviders.load(present)
    # The service still starts, says so on /healthz, and answers 503 instead of crashing.
    app = create_app(Settings(db_path=str(tmp_path / "down.sqlite3")), providers=None)
    client = TestClient(app)
    assert client.get("/healthz").json()["providers_ready"] is False
    response = client.post("/v1/try", json={"prompt": "anything"})
    assert response.status_code == 503 and response.json()["error"]["code"] == "providers_unavailable"
    assert client.get("/v1/examples").json()["examples"] == []


# ---- the real recorded data ----------------------------------------------------------------


def _canonical(text: str) -> str:
    """SPEC section 1, written out again here so the check does not lean on the code under test."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).strip("*_`\"' ")


def _extract(content: str) -> str:
    index = content.rfind("ANSWER:")
    if index < 0:
        return ""
    lines = content[index + 7 :].splitlines()
    return _canonical(lines[0]) if lines else ""


def _raw_calls() -> dict[str, dict[int, tuple[str, float]]]:
    out: dict[str, dict[int, tuple[str, float]]] = {}
    for line in DEFAULT_CALLS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("kind") == "solve":
            content = "" if row.get("error") else (row.get("content") or "")
            out.setdefault(row["agent"], {})[int(row["task"])] = (_extract(content), float(row.get("usd") or 0.0))
    return out


def _real_tasks() -> list[tuple[str, str]]:
    repo = DEFAULT_CALLS.parent.parent
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    try:
        from agent_economy.real.tasks import make_tasks  # type: ignore[import-not-found]

        return [(task.prompt, task.answer) for task in make_tasks(180)]
    finally:
        sys.path.remove(str(repo))
        sys.dont_write_bytecode = saved


@pytest.fixture(scope="module")
def recorded() -> RecordedProviders:
    try:
        return RecordedProviders.load()
    except ProvidersUnavailable as error:
        pytest.skip(str(error))


def test_evaluation_end_to_end_on_recorded_data(make_service: MakeService, recorded: RecordedProviders) -> None:
    service = make_service(recorded, seed=7)
    key_id, _, auth = service.new_key(50_000_000)
    examples = service.client.get("/v1/examples", params={"limit": 50}).json()
    assert examples["total"] == 180 and len(examples["examples"]) == 50
    tasks = _real_tasks()
    assert [(e["prompt"], e["expected"]) for e in examples["examples"]] == tasks[:50]

    items = [{"prompt": prompt, "expected": expected} for prompt, expected in tasks[:50]]
    created = service.client.post("/v1/evaluations", json=items, headers=auth)
    assert created.status_code == 202, created.text
    result = service.client.get(created.json()["status_url"], headers=auth).json()
    assert result["status"] == "done" and result["items_done"] == 50
    summary, rows = result["summary"], result["rows"]
    assert (summary["items"], summary["evaluated"], summary["skipped"]) == (50, 50, 0)

    # Independent recomputation from the raw calls file.
    raw = _raw_calls()
    baseline = POOL[0]
    assert summary["trusted_alone"]["model"] == TRUSTED_MODEL and summary["low_cost_alone"]["model"] == baseline
    truth = [_canonical(expected) for _, expected in tasks[:50]]
    types = [e["task_class"] for e in examples["examples"]]
    assert set(types) == {"arith", "string", "trace"}
    for name, model in (("trusted_alone", TRUSTED_MODEL), ("low_cost_alone", baseline)):
        correct = sum(raw[model][t][0] == truth[t] for t in range(50))
        assert summary[name]["correct"] == correct
        assert summary[name]["accuracy"] == pytest.approx(correct / 50)
        assert summary[name]["model_cost_usd"] == pytest.approx(sum(raw[model][t][1] for t in range(50)), abs=1e-8)

    correct = charged = 0
    cost = 0.0
    outcomes = {"agreed": 0, "resolved": 0, "no_answer": 0}
    for t, row in enumerate(rows):
        first, second = row["pipeline"]["providers"][:2]
        assert first != second and {first, second} <= set(POOLS[5])
        assert row["task_class"] == types[t]
        a, b = raw[first][t][0], raw[second][t][0]
        trusted = raw[TRUSTED_MODEL][t][0]
        cost += raw[first][t][1] + raw[second][t][1]
        if a and a == b:
            final, outcome, price = a, "agreed", 2 * 10_100
        else:
            cost += raw[TRUSTED_MODEL][t][1]
            final, outcome = trusted, ("resolved" if trusted else "no_answer")
            price = (101_000 + 10_100 * ((a == trusted) + (b == trusted))) if trusted else 0
        outcomes[outcome] += 1
        charged += price
        correct += bool(final) and final == truth[t]
        assert row["status"] == outcome and (row["pipeline"]["answer"] or "") == final, t
        assert row["pipeline"]["correct"] == (bool(final) and final == truth[t])
        assert row["pipeline"]["charged"] == price
    assert summary["pipeline"]["correct"] == correct
    assert summary["pipeline"]["accuracy"] == pytest.approx(correct / 50)
    assert summary["pipeline"]["model_cost_usd"] == pytest.approx(cost, abs=1e-8)
    assert {k: summary["pipeline"][k] for k in outcomes} == outcomes
    assert summary["pipeline"]["charged"] == charged == 50_000_000 - service.store.balance(key_id)
    # Sanity on the data itself: the trusted model is right far more often than chance, and costs more.
    assert summary["trusted_alone"]["correct"] >= 45
    assert summary["trusted_alone"]["model_cost_usd"] > summary["pipeline"]["model_cost_usd"]
    print(json.dumps(summary, indent=1))


def test_recorded_example_through_answers(make_service: MakeService, recorded: RecordedProviders) -> None:
    service = make_service(recorded)
    _, _, auth = service.new_key(1_000_000)
    prompt, _ = _real_tasks()[0]
    body = service.client.post("/v1/answers", json={"prompt": prompt}, headers=auth).json()
    assert body["status"] in ("agreed", "resolved") and body["answer"]
    receipt = service.client.get(f"/v1/receipts/{body['receipt_id']}", headers=auth).json()
    assert receipt["mode"] == "recorded" and receipt["prompt_chars"] == len(prompt)
    assert receipt["task_class"] == "arith"  # the recorded task's type, since the request named no class
    padded = service.client.post("/v1/answers", json={"prompt": prompt + "\n"}, headers=auth)
    assert padded.status_code == 200  # surrounding whitespace does not defeat the exact match
