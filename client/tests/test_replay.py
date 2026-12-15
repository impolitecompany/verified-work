from __future__ import annotations

import json
from pathlib import Path

import pytest

from vw_client.export import SCHEMA, build_export
from vw_client.export import main as export_main
from vw_client.replay import (
    BUDGET,
    DEFAULT_CALLS,
    POOLS,
    TRUSTED_MODEL,
    TaskTypesUnavailable,
    load_calls,
    load_tasks,
    main,
    run_replay,
)

POOL = POOLS[3]
REPO = DEFAULT_CALLS.parent.parent
HAVE_CALLS = DEFAULT_CALLS.exists()
HAVE_TASKS = HAVE_CALLS and load_tasks(REPO, 180) is not None


def write_calls(path: Path, rows: list[tuple[str, int, str]]) -> None:
    lines = [
        json.dumps({"agent": agent, "task": task, "kind": "solve", "content": content, "error": None, "usd": 0.001})
        for agent, task, content in rows
    ]
    lines.append(json.dumps({"agent": POOL[0], "task": 0, "kind": "bid", "content": "ANSWER: 9", "usd": 9.0}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def synthetic(tmp_path: Path) -> Path:
    """Task 0: all agree up to markdown. Task 1: cheap models all differ. Task 2: nobody answers."""
    rows: list[tuple[str, int, str]] = []
    for index, model in enumerate(POOL):
        wrapped = "x\n**ANSWER: 7**" if index == 0 else "x\nANSWER: 7"
        rows += [(model, 0, wrapped), (model, 1, f"ANSWER: {index}"), (model, 2, "no marker")]
    rows += [(TRUSTED_MODEL, 0, "ANSWER: 7"), (TRUSTED_MODEL, 1, "ANSWER: `1`"), (TRUSTED_MODEL, 2, "")]
    path = tmp_path / "real" / "calls.jsonl"
    path.parent.mkdir()
    write_calls(path, rows)
    return path


def test_replay_on_synthetic_file(synthetic: Path) -> None:
    calls = load_calls(synthetic, POOL)
    assert calls.answers[POOL[0]] == {0: "7**", 1: "0", 2: ""}  # bid rows ignored, no marker is no answer
    assert calls.usd[POOL[0]] == {0: 0.001, 1: 0.001, 2: 0.001}
    run = run_replay(synthetic, seed=1)
    assert [row.outcome for row in run.rows] == ["agreed", "resolved", "refunded"]
    assert all(row.correct is None and row.task_type is None for row in run.rows)  # no ground truth here
    charged = sum(sum(row.charges.values()) for row in run.rows)
    assert charged + sum(row.refund for row in run.rows) == 3 * BUDGET
    assert sum(sum(row.receipts.values()) for row in run.rows) + sum(row.fee for row in run.rows) == charged
    assert run.rows[0].model_cost_usd == pytest.approx(0.002)  # two cheap solves
    assert run.rows[1].model_cost_usd == pytest.approx(0.003)  # plus the trusted solve
    assert run.trusted_only_usd == pytest.approx(0.003)
    assert sum(run.earned.values()) == sum(sum(row.receipts.values()) for row in run.rows)
    assert any(line.startswith("passed by agreement: 1 ") for line in run.lines())


def test_best_pair_mode_skips_cleanly_without_task_types(
    synthetic: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(TaskTypesUnavailable):
        run_replay(synthetic, mode="best-pair")
    assert main(["--calls", str(synthetic), "--mode", "best-pair"]) == 0
    assert "skipped" in capsys.readouterr().out
    with pytest.raises(ValueError):
        run_replay(synthetic, mode="nonsense")


def test_main_reports_a_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--calls", str(tmp_path / "absent.jsonl")]) == 1
    assert "not found" in capsys.readouterr().out
    assert export_main([str(tmp_path / "out.json"), "--calls", str(tmp_path / "absent.jsonl")]) == 1


def test_export_shape(synthetic: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.json"
    assert export_main([str(out), "--calls", str(synthetic), "--seed", "1"]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data == json.loads(json.dumps(build_export(run_replay(synthetic, seed=1), source="calls.jsonl")))
    assert data["schema"] == SCHEMA and data["mode"] == "ranked" and data["config"]["feeBps"] == 250
    totals = data["totals"]
    assert (totals["jobs"], totals["agreed"], totals["escalated"], totals["refunded"]) == (3, 1, 2, 1)
    assert totals["charged"] + totals["refunds"] == totals["budget"] == 3 * BUDGET
    assert totals["providerReceipts"] + totals["treasuryFees"] == totals["charged"]
    assert totals["modelCostUsd"]["trustedOnEveryTask"] == pytest.approx(0.003)
    assert [p["role"] for p in data["providers"]] == ["cheap", "cheap", "cheap", "trusted"]
    for provider in data["providers"]:
        assert {"model", "address", "jobs", "passes", "passRate", "price", "earned", "records"} <= set(provider)
        assert provider["jobs"] == sum(r["jobs"] for r in provider["records"])
    assert sum(p["earned"] for p in data["providers"]) == totals["providerReceipts"]
    job = data["jobs"][0]
    assert job["agreed"] and not job["escalated"] and job["finalAnswerHash"].startswith("0x")
    assert job["charged"] == sum(job["charges"].values()) and job["charged"] + job["refund"] == job["budget"]
    assert data["jobs"][2]["finalAnswerHash"] is None and data["jobs"][2]["refund"] == BUDGET


@pytest.mark.skipif(not HAVE_CALLS, reason="recorded calls file not present")
def test_replay_recorded_model_outputs() -> None:
    run = run_replay(DEFAULT_CALLS, seed=0)
    print("\n" + "\n".join(run.lines()))
    assert len(run.rows) == 180 and run.count("agreed") + run.count("resolved") + run.count("refunded") == 180
    charged = sum(sum(row.charges.values()) for row in run.rows)
    assert charged + sum(row.refund for row in run.rows) == 180 * BUDGET
    assert sum(sum(row.receipts.values()) for row in run.rows) + sum(row.fee for row in run.rows) == charged
    assert len({frozenset(row.pair) for row in run.rows}) == 3
    assert 0 < run.count("agreed") < 180  # real models neither always agree nor never agree
    assert run_replay(DEFAULT_CALLS, seed=0).lines() == run.lines()  # deterministic for a seed


@pytest.mark.skipif(not HAVE_TASKS, reason="agent_economy task definitions not importable")
def test_replay_best_pair_per_task_type() -> None:
    before = sorted(p.name for p in (REPO / "agent_economy" / "real").iterdir())
    run = run_replay(DEFAULT_CALLS, seed=0, mode="best-pair", pool=POOLS[5])
    print("\n" + "\n".join(run.lines()))
    assert sorted(p.name for p in (REPO / "agent_economy" / "real").iterdir()) == before  # nothing written there
    assert len(run.rows) == 180 and set(run.best_pairs) == {"arith", "string", "trace"}
    for row in run.rows:
        assert row.task_type is not None and set(row.pair) == set(run.best_pairs[row.task_type])
    assert run.count("agreed") > run_replay(DEFAULT_CALLS, seed=0).count("agreed")  # beats random pairing
    assert run.count("agreed") / 180 > 0.6
    assert all(row.correct is not None for row in run.rows if row.answer_hash is not None)
