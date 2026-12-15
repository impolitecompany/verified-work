"""The API on scripted providers: outcomes, billing, limits, receipts, hygiene. No network, no recorded data."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

import pytest
from conftest import (
    LOW_A,
    LOW_ALL_IN,
    LOW_B,
    LOW_COST_NANO,
    REQUIRED_BUDGET,
    TRUSTED,
    TRUSTED_ALL_IN,
    TRUSTED_COST_NANO,
    MakeService,
    Service,
)

from vw_service import admin
from vw_service.store import KEY_PREFIX


def by_name(body: dict) -> dict[str, dict]:  # type: ignore[type-arg]
    return {p["name"]: p for p in body["providers"]}


def test_agreement_is_the_answer_and_both_low_cost_providers_are_paid(service: Service) -> None:
    service.providers.script("q", " **42** ", "42", trusted="never asked")
    key_id, _, auth = service.new_key(1_000_000)
    response = service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answer"] == "42" and body["status"] == "agreed" and body["billed"] is True
    assert by_name(body) == {
        LOW_A: {"name": LOW_A, "role": "low_cost", "answered": True, "matched_final": True},
        LOW_B: {"name": LOW_B, "role": "low_cost", "answered": True, "matched_final": True},
    }
    assert body["charged"] == 2 * LOW_ALL_IN == 20_200
    assert body["fee"] == 400  # 2 * floor(10000 * 200 / 20000) per paid provider
    assert body["model_cost_usd"] == pytest.approx(2 * LOW_COST_NANO / 1e9)
    assert body["baseline"]["trusted_model_cost_usd"] == pytest.approx(TRUSTED_COST_NANO / 1e9)
    assert service.store.balance(key_id) == 1_000_000 - 20_200
    assert TRUSTED not in {model for model, _ in service.providers.calls}  # the expensive model was not used


def test_mismatch_is_resolved_by_the_trusted_provider(service: Service) -> None:
    service.providers.script("q", "1", "2", trusted="2")
    key_id, _, auth = service.new_key(1_000_000)
    body = service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth).json()
    assert body["answer"] == "2" and body["status"] == "resolved"
    providers = by_name(body)
    assert providers[LOW_A]["matched_final"] is False and providers[LOW_A]["answered"] is True
    assert providers[LOW_B]["matched_final"] is True
    assert providers[TRUSTED] == {"name": TRUSTED, "role": "trusted", "answered": True, "matched_final": True}
    assert body["charged"] == TRUSTED_ALL_IN + LOW_ALL_IN == 111_100  # the provider that was wrong is not paid
    assert body["fee"] == 2 * 1000 + 2 * 100
    assert body["model_cost_usd"] == pytest.approx((2 * LOW_COST_NANO + TRUSTED_COST_NANO) / 1e9)
    assert service.store.balance(key_id) == 1_000_000 - 111_100


def test_no_answer_is_not_charged(service: Service) -> None:
    service.providers.script("q", "", "", trusted="")
    key_id, _, auth = service.new_key(1_000_000)
    response = service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth)
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] is None and body["status"] == "no_answer"
    assert body["charged"] == 0 and body["fee"] == 0
    assert all(not p["answered"] and not p["matched_final"] for p in body["providers"])
    assert service.store.balance(key_id) == 1_000_000
    assert [kind for kind, _, _ in service.store.ledger_entries(key_id)] == ["credit"]
    # It still cost real model money, which the response reports.
    assert body["model_cost_usd"] == pytest.approx((2 * LOW_COST_NANO + TRUSTED_COST_NANO) / 1e9)


def test_one_missing_low_cost_answer_escalates(service: Service) -> None:
    service.providers.script("q", "", "7", trusted="7")
    _, _, auth = service.new_key(1_000_000)
    body = service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth).json()
    assert body["status"] == "resolved" and body["answer"] == "7"
    assert by_name(body)[LOW_A] == {"name": LOW_A, "role": "low_cost", "answered": False, "matched_final": False}
    assert body["charged"] == TRUSTED_ALL_IN + LOW_ALL_IN


def test_insufficient_credit_is_402_and_nothing_runs(service: Service) -> None:
    service.providers.script("q", "1", "1")
    key_id, _, auth = service.new_key(REQUIRED_BUDGET - 1)
    response = service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth)
    assert response.status_code == 402
    error = response.json()["error"]
    assert error["code"] == "insufficient_credit"
    assert error["balance"] == REQUIRED_BUDGET - 1 and error["required"] == REQUIRED_BUDGET == 121_200
    assert service.providers.calls == [] and service.store.balance(key_id) == REQUIRED_BUDGET - 1
    service.store.credit(key_id, 1, "top up")
    assert service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth).status_code == 200


def test_max_price_bounds_the_budget(service: Service) -> None:
    service.providers.script("q", "1", "1")
    _, _, auth = service.new_key(1_000_000)
    low = service.client.post("/v1/answers", json={"prompt": "q", "max_price": REQUIRED_BUDGET - 1}, headers=auth)
    assert low.status_code == 422 and low.json()["error"]["code"] == "max_price_too_low"
    assert low.json()["error"]["required"] == REQUIRED_BUDGET
    ok = service.client.post("/v1/answers", json={"prompt": "q", "max_price": 500_000}, headers=auth)
    assert ok.status_code == 200 and ok.json()["charged"] == 2 * LOW_ALL_IN  # the rest of the budget is not charged


def test_answers_needs_a_valid_key(service: Service) -> None:
    missing = service.client.post("/v1/answers", json={"prompt": "q"})
    assert missing.status_code == 401 and missing.json()["error"]["code"] == "missing_api_key"
    bad = service.client.post("/v1/answers", json={"prompt": "q"}, headers={"Authorization": "Bearer vwk_nope"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_api_key"
    key_id, _, auth = service.new_key(1_000_000)
    assert service.client.get("/v1/account", headers=auth).status_code == 200
    assert service.store.revoke_key(key_id)
    assert service.client.get("/v1/account", headers=auth).status_code == 401


def test_trial_needs_no_key_and_is_limited_per_ip(make_service: MakeService) -> None:
    service = make_service(trial_runs_per_ip_per_day=5)
    service.providers.script("q", "x", "x")
    for run in range(5):
        response = service.client.post("/v1/try", json={"prompt": "q"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "agreed" and body["billed"] is False
        assert body["trial"]["runs_left_today"] == 4 - run
    sixth = service.client.post("/v1/try", json={"prompt": "q"})
    assert sixth.status_code == 429
    assert sixth.json()["error"]["code"] == "trial_limit_reached" and "Retry-After" in sixth.headers
    assert len(service.providers.calls) == 10  # the refused run called no model


def test_trial_stops_at_the_global_daily_spend_cap(make_service: MakeService) -> None:
    # One agreed run costs 200000 nano-dollars of model spend; the cap is passed after the second.
    service = make_service(trial_daily_spend_cap_nano=300_000, trial_runs_per_ip_per_day=100)
    service.providers.script("q", "x", "x")
    assert service.client.post("/v1/try", json={"prompt": "q"}).status_code == 200
    assert service.client.post("/v1/try", json={"prompt": "q"}).status_code == 200
    assert service.store.spend_today("trial") == 400_000
    third = service.client.post("/v1/try", json={"prompt": "q"})
    assert third.status_code == 429
    error = third.json()["error"]
    assert error["code"] == "trial_budget_exhausted" and "trial budget" in error["message"]
    assert len(service.providers.calls) == 4
    # A key is not affected by the trial budget.
    _, _, auth = service.new_key(1_000_000)
    assert service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth).status_code == 200
    assert service.store.spend_today("trial") == 400_000


def test_prompt_length_and_body_size_limits(make_service: MakeService) -> None:
    service = make_service(max_prompt_chars=10, max_body_bytes=200)
    long = service.client.post("/v1/try", json={"prompt": "x" * 11})
    assert long.status_code == 422 and long.json()["error"]["code"] == "prompt_too_long"
    assert service.client.post("/v1/try", json={"prompt": "x" * 10}).status_code == 200
    huge = service.client.post("/v1/try", json={"prompt": "x" * 500})
    assert huge.status_code == 413 and huge.json()["error"]["code"] == "body_too_large"
    assert service.providers.calls and all(len(prompt) == 10 for _, prompt in service.providers.calls)


def test_forwarded_for_is_trusted_only_behind_a_proxy(make_service: MakeService, tmp_path: Path) -> None:
    direct = make_service(trial_runs_per_ip_per_day=1)
    direct.providers.script("q", "x", "x")
    assert (
        direct.client.post("/v1/try", json={"prompt": "q"}, headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200
    )
    spoofed = direct.client.post("/v1/try", json={"prompt": "q"}, headers={"X-Forwarded-For": "2.2.2.2"})
    assert spoofed.status_code == 429  # the header is ignored: same peer

    proxied = make_service(trial_runs_per_ip_per_day=1, behind_proxy=True, db_path=str(tmp_path / "proxied.sqlite3"))
    proxied.providers.script("q", "x", "x")
    first = proxied.client.post("/v1/try", json={"prompt": "q"}, headers={"X-Forwarded-For": "9.9.9.9, 1.1.1.1"})
    other = proxied.client.post("/v1/try", json={"prompt": "q"}, headers={"X-Forwarded-For": "9.9.9.9, 2.2.2.2"})
    again = proxied.client.post("/v1/try", json={"prompt": "q"}, headers={"X-Forwarded-For": "8.8.8.8, 2.2.2.2"})
    # Only the entry the proxy appended counts; the client-supplied part to its left does not.
    assert (first.status_code, other.status_code, again.status_code) == (200, 200, 429)


def test_rate_limits_by_ip_and_by_key(make_service: MakeService, tmp_path: Path) -> None:
    by_ip = make_service(rate_per_ip_per_minute=3)
    assert [by_ip.client.get("/v1/info").status_code for _ in range(4)] == [200, 200, 200, 429]
    assert by_ip.client.get("/healthz").status_code == 200

    by_key = make_service(rate_per_key_per_minute=2, db_path=str(tmp_path / "by_key.sqlite3"))
    _, _, auth = by_key.new_key(1_000_000)
    _, _, other = by_key.new_key(1_000_000)
    codes = [by_key.client.get("/v1/account", headers=auth).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert by_key.client.get("/v1/account", headers=other).status_code == 200


def test_receipt_holds_the_job_record(service: Service) -> None:
    service.providers.script("the task", "`1`", "2", trusted="2")
    _, _, auth = service.new_key(1_000_000)
    _, _, stranger = service.new_key(1_000_000)
    answer = service.client.post("/v1/answers", json={"prompt": "the task", "task_class": "sums"}, headers=auth).json()
    receipt_id = answer["receipt_id"]
    response = service.client.get(f"/v1/receipts/{receipt_id}", headers=auth)
    assert response.status_code == 200
    receipt = response.json()
    assert receipt["receipt_id"] == receipt_id and receipt["status"] == "resolved" and receipt["task_class"] == "sums"
    assert receipt["answer"] == "2" and receipt["answer_hash"].startswith("0x") and len(receipt["answer_hash"]) == 66
    lines = {p["name"]: p for p in receipt["providers"]}
    assert lines[LOW_A] == {
        "name": LOW_A, "role": "low_cost", "answered": True, "canonical_answer": "1", "matched_final": False,
        "charged": 0, "paid": 0,
    }  # fmt: skip
    assert lines[LOW_B]["canonical_answer"] == "2" and lines[LOW_B]["matched_final"] is True
    assert (lines[LOW_B]["charged"], lines[LOW_B]["paid"]) == (10_100, 9_900)
    assert (lines[TRUSTED]["charged"], lines[TRUSTED]["paid"]) == (101_000, 99_000)
    assert receipt["charged"] == answer["charged"] == 111_100 and receipt["fee"] == 2_200
    assert receipt["budget"] == REQUIRED_BUDGET and receipt["refund"] == REQUIRED_BUDGET - 111_100
    assert sum(p["paid"] for p in receipt["providers"]) + receipt["fee"] == receipt["charged"]
    assert receipt["prompt_chars"] == 8 and "the task" not in response.text  # the prompt itself is not stored
    # A keyed receipt is only visible to its key.
    assert service.client.get(f"/v1/receipts/{receipt_id}").status_code == 404
    assert service.client.get(f"/v1/receipts/{receipt_id}", headers=stranger).status_code == 404
    assert service.client.get("/v1/receipts/rcpt_missing", headers=auth).status_code == 404
    # A trial receipt is reachable by its unguessable id.
    trial = service.client.post("/v1/try", json={"prompt": "the task"}).json()
    assert service.client.get(f"/v1/receipts/{trial['receipt_id']}").json()["billed"] is False


def test_raw_key_is_never_stored(service: Service) -> None:
    key_id, raw_key, auth = service.new_key(1_000_000)
    assert raw_key.startswith(KEY_PREFIX) and len(raw_key) > 40
    service.providers.script("q", "1", "1")
    assert service.client.post("/v1/answers", json={"prompt": "q"}, headers=auth).status_code == 200
    con = sqlite3.connect(service.settings.db_path)
    stored = con.execute("SELECT key_hash FROM keys WHERE id = ?", (key_id,)).fetchone()[0]
    dump = "\n".join(con.iterdump())
    con.close()
    assert stored == hashlib.sha256(raw_key.encode()).hexdigest()
    assert raw_key not in dump and raw_key.removeprefix(KEY_PREFIX) not in dump
    for path in Path(service.settings.db_path).parent.glob("service.sqlite3*"):
        assert raw_key.encode() not in path.read_bytes()


def test_ledger_conservation(service: Service) -> None:
    key_id, _, auth = service.new_key(600_000)
    service.store.credit(key_id, 400_000, "second top up")
    scripts = [("a", "1", "1", ""), ("b", "1", "2", "2"), ("c", "", "", ""), ("d", "1", "2", "3"), ("e", "x", "x", "")]
    reported: dict[str, int] = {}
    for prompt, low_a, low_b, trusted in scripts:
        service.providers.script(prompt, low_a, low_b, trusted)
        body = service.client.post("/v1/answers", json={"prompt": prompt}, headers=auth).json()
        reported[body["receipt_id"]] = body["charged"]
    assert list(reported.values()) == [20_200, 111_100, 0, 101_000, 20_200]

    entries = service.store.ledger_entries(key_id)
    balance = service.store.balance(key_id)
    assert sum(amount for _, amount, _ in entries) == balance == 1_000_000 - sum(reported.values())
    debits = {reference: -amount for kind, amount, reference in entries if kind == "debit"}
    assert debits == {receipt: charged for receipt, charged in reported.items() if charged}  # nothing for no_answer
    account = service.client.get("/v1/account", headers=auth).json()
    assert account["balance"] == balance and account["balance_usd"] == "0.747500"
    assert account["usage"] == {
        "answers": 5,
        "by_status": {"agreed": 2, "resolved": 2, "no_answer": 1},
        "credited_total": 1_000_000,
        "charged_total": sum(reported.values()),
    }
    # The in-memory backend agrees: nothing is left in escrow and every token is accounted for.
    backend = service.client.app.state.pipeline.backend  # type: ignore[attr-defined]
    assert backend.escrow == 0 and backend.total_supply() == 5 * REQUIRED_BUDGET
    assert backend.balance_of(backend.treasury) == 400 + 2_200 + 0 + 2_000 + 400


def test_evaluation_on_scripted_providers(service: Service) -> None:
    service.providers.script("p0", "a", "a", trusted="a")  # agreed and right
    service.providers.script("p1", "b", "c", trusted="c")  # resolved and right; low-a alone is wrong
    service.providers.script("p2", "x", "x", trusted="d")  # agreed on a wrong answer; trusted alone is right
    service.providers.script("p3", "", "", trusted="")  # nobody answers
    items = [{"prompt": f"p{i}", "expected": e} for i, e in enumerate(["a", " **c** ", "d", "e"])]
    key_id, _, auth = service.new_key(1_000_000)
    created = service.client.post("/v1/evaluations", json=items, headers=auth)
    assert created.status_code == 202, created.text
    assert service.client.get(created.json()["status_url"]).status_code == 404  # keyed: needs the key
    result = service.client.get(created.json()["status_url"], headers=auth).json()
    assert result["status"] == "done" and result["items_done"] == 4
    summary = result["summary"]
    assert (summary["items"], summary["evaluated"], summary["skipped"]) == (4, 4, 0)
    assert summary["pipeline"]["correct"] == 2 and summary["pipeline"]["accuracy"] == 0.5
    assert (summary["pipeline"]["agreed"], summary["pipeline"]["resolved"], summary["pipeline"]["no_answer"]) == (
        2,
        1,
        1,
    )
    assert summary["trusted_alone"] == {
        "model": TRUSTED, "correct": 3, "accuracy": 0.75, "model_cost_usd": pytest.approx(4 * TRUSTED_COST_NANO / 1e9),
    }  # fmt: skip
    assert summary["low_cost_alone"]["model"] == LOW_A and summary["low_cost_alone"]["correct"] == 1
    assert summary["low_cost_alone"]["model_cost_usd"] == pytest.approx(4 * LOW_COST_NANO / 1e9)
    # Pipeline model cost: two low-cost calls per item, plus the trusted model on the two escalated items.
    assert summary["pipeline"]["model_cost_usd"] == pytest.approx((8 * LOW_COST_NANO + 2 * TRUSTED_COST_NANO) / 1e9)
    assert summary["pipeline"]["charged"] == 20_200 + 111_100 + 20_200 + 0
    assert service.store.balance(key_id) == 1_000_000 - summary["pipeline"]["charged"]
    assert [row["pipeline"]["correct"] for row in result["rows"]] == [True, True, False, False]
    assert all("p" + str(row["index"]) not in json.dumps(row["prompt_sha256"]) for row in result["rows"])
    assert len(service.providers.calls) == 12  # each model once per item, shared between baselines and pipeline


def test_unkeyed_evaluation_counts_against_trial_limits(make_service: MakeService) -> None:
    service = make_service(trial_runs_per_ip_per_day=2, trial_daily_spend_cap_nano=10_000_000, eval_max_items=3)
    for prompt in ("p0", "p1", "p2"):
        service.providers.script(prompt, "a", "a", trusted="a")
    items = [{"prompt": p, "expected": "a"} for p in ("p0", "p1", "p2")]
    too_many = service.client.post("/v1/evaluations", json=[*items, items[0]])
    assert too_many.status_code == 422 and too_many.json()["error"]["code"] == "bad_item_count"
    created = service.client.post("/v1/evaluations", json={"items": items})
    assert created.status_code == 202
    result = service.client.get(created.json()["status_url"]).json()
    # Each item costs 5.2e6 nano (both baselines plus the second low-cost model); two of them pass the cap of 10e6.
    assert [row["status"] for row in result["rows"]] == ["agreed", "agreed", "skipped"]
    assert result["rows"][2]["skip_reason"] == "trial_budget_exhausted"
    assert result["summary"]["evaluated"] == 2 and result["summary"]["pipeline"]["charged"] == 2 * 20_200
    assert service.store.spend_today("trial") == 2 * (2 * LOW_COST_NANO + TRUSTED_COST_NANO)
    refused = service.client.post("/v1/evaluations", json=items)
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "trial_budget_exhausted"
    assert service.client.post("/v1/try", json={"prompt": "p0"}).status_code == 429


def test_errors_are_structured_and_do_not_echo_input(service: Service) -> None:
    secret = "do-not-echo-this-prompt"
    response = service.client.post("/v1/try", json={"prompt": secret, "task_class": "Not Valid", "extra": 1})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request" and {f["field"] for f in error["fields"]} == {
        "body.task_class",
        "body.extra",
    }
    assert secret not in response.text
    assert service.client.get("/v1/nothing").json()["error"]["code"] == "not_found"
    assert service.client.put("/v1/try", json={}).json()["error"]["code"] == "method_not_allowed"
    not_json = service.client.post("/v1/try", content=b"{", headers={"Content-Type": "application/json"})
    assert not_json.status_code == 422 and not_json.json()["error"]["code"] == "invalid_request"
    assert "x-request-id" in response.headers


def test_logs_carry_ids_and_lengths_but_no_prompt_or_key(service: Service) -> None:
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = Capture()
    logging.getLogger("vw_service").addHandler(handler)
    try:
        prompt, answer = "a very private prompt 123", "a-private-answer"
        service.providers.script(prompt, answer, answer)
        _, raw_key, auth = service.new_key(1_000_000)
        assert service.client.post("/v1/answers", json={"prompt": prompt}, headers=auth).status_code == 200
        assert service.client.post("/v1/try", json={"prompt": prompt}).status_code == 200
        items = [{"prompt": prompt, "expected": answer}]
        assert service.client.post("/v1/evaluations", json=items, headers=auth).status_code == 202
    finally:
        logging.getLogger("vw_service").removeHandler(handler)
    text = "\n".join(records)
    jobs = [json.loads(line) for line in records if json.loads(line)["event"] == "job"]
    assert len(jobs) == 2 and jobs[0]["prompt_chars"] == len(prompt) and jobs[0]["receipt_id"].startswith("rcpt_")
    assert prompt not in text and answer not in text and raw_key not in text and "private" not in text


def test_cors_is_off_by_default_and_configurable(make_service: MakeService, tmp_path: Path) -> None:
    origin = {"Origin": "https://page.example"}
    assert "access-control-allow-origin" not in make_service().client.get("/healthz", headers=origin).headers
    allowed = make_service(cors_origins=("https://page.example",), db_path=str(tmp_path / "cors.sqlite3"))
    assert (
        allowed.client.get("/healthz", headers=origin).headers["access-control-allow-origin"] == "https://page.example"
    )
    other = allowed.client.get("/healthz", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers


def test_admin_cli_creates_keys_and_adds_credit(
    tmp_path: Path, make_service: MakeService, capsys: pytest.CaptureFixture[str]
) -> None:
    db = str(tmp_path / "service.sqlite3")
    assert admin.main(["--db", db, "create-key", "--label", "acme"]) == 0
    out = capsys.readouterr().out
    raw_key = next(line.split(": ")[1] for line in out.splitlines() if line.startswith("api_key"))
    assert admin.main(["--db", db, "add-credit", "--key-id", "1", "--usd", "5"]) == 0
    assert "5.000000 USD" in capsys.readouterr().out
    assert (
        admin.main(["--db", db, "add-credit", "--key-id", "1", "--usd", "0.0000001"]) == 2
    )  # finer than a micro-dollar
    assert admin.main(["--db", db, "add-credit", "--key-id", "99", "--usd", "1"]) == 2
    capsys.readouterr()
    service = make_service()
    account = service.client.get("/v1/account", headers={"Authorization": f"Bearer {raw_key}"}).json()
    assert account["label"] == "acme" and account["balance"] == 5_000_000
    assert service.store.ledger_entries(1) == [("credit", 5_000_000, "manual")]
    assert admin.main(["--db", db, "revoke-key", "--key-id", "1"]) == 0
    assert service.client.get("/v1/account", headers={"Authorization": f"Bearer {raw_key}"}).status_code == 401
