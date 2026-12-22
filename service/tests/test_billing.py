"""Per-job billing on scripted models: the debit per completed job, trial credit first, the daily trial spend
cap, 402 when the credit is used up, each credit notice sent once per grant, over-price jobs flagged, paid
credit added by the operator, and what the customer sees."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from account_harness import PRICE, build, dev_signup

from vw_service import admin
from vw_service.config import BillingSettings
from vw_service.store import DAY

AGREE, SPLIT, NOBODY = "What is 6 * 7?", "Spell 42 in words.", "Unanswerable."


def scripted(world: object) -> None:
    providers = world.providers  # type: ignore[attr-defined]
    providers.script(AGREE, "42", "42")
    providers.script(SPLIT, "forty-two", "fourty two", "forty-two")


def notices(world: object, kind: str) -> int:
    return sum(1 for m in world.mailer.sent if m.kind == kind)  # type: ignore[attr-defined]


def test_a_completed_job_debits_its_price_and_records_its_cost(tmp_path: Path) -> None:
    world = build(tmp_path, billing=BillingSettings(mode="per_job", job_price_micro=PRICE, gas_nano_per_job=7_000))
    scripted(world)
    owner = world.sign_up("ada@example.com")
    answered = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"])
    assert answered.status_code == 200, answered.text
    body = answered.json()
    assert body["answer"] == "42" and body["charged"] == PRICE and body["price"] == PRICE and body["pricing"] == "per_job"
    assert body["balance"] == 10_000_000 - PRICE and body["decided_by"] == "low_cost"
    assert not {"fee", "flat_fee", "model_cost_usd"} & set(body)
    assert all("paid" not in line for line in body["providers"])

    # The receipt shows the price, not the execution cost.
    receipt = world.client.get(f"/v1/receipts/{body['receipt_id']}", headers=owner["auth"]).json()
    assert receipt["charged"] == PRICE and receipt["pricing"] == "per_job" and "fee" not in receipt

    escalated = world.client.post("/v1/answers", json={"prompt": SPLIT}, headers=owner["auth"]).json()
    assert escalated["answer"] == "forty-two" and escalated["decided_by"] == "trusted"
    # A job with no answer is not charged.
    nothing = world.client.post("/v1/answers", json={"prompt": NOBODY}, headers=owner["auth"]).json()
    assert nothing["charged"] == 0 and nothing["balance"] == 10_000_000 - 2 * PRICE

    with world.store.database.begin(False) as con:
        rows = con.execute(
            "SELECT decided_by, price_micro, trial_micro, model_nano, gas_nano, cost_nano, over_price FROM job_costs ORDER BY created_at, decided_by"
        ).fetchall()
    # Two low-cost calls at 100000 nano; three calls (two low-cost, one trusted at 5000000 nano) for the split.
    assert sorted((str(r[0]), int(r[3])) for r in rows) == [("low_cost", 200_000), ("trusted", 5_200_000)]
    for row in rows:
        assert int(row[1]) == PRICE and int(row[2]) == PRICE and int(row[4]) == 7_000 and int(row[6]) == 0
        assert int(row[5]) >= int(row[3]) + 7_000
    ledger = world.client.get("/v1/ledger", headers=owner["auth"]).json()
    # Trial grant, two debits kept, one hold given back with its release.
    assert [e["funding"] for e in ledger["entries"]][-1] == "trial"
    assert ledger["trial"] == 10_000_000 - 2 * PRICE and ledger["paid"] == 0


def test_credit_exhausted_is_402_and_each_notice_is_sent_once(tmp_path: Path) -> None:
    world = build(
        tmp_path,
        signup=dev_signup(trial_credit_micro=5 * PRICE),
        billing=BillingSettings(mode="per_job", job_price_micro=PRICE, low_balance_bps=3_000),
    )
    scripted(world)
    owner = world.sign_up("ada@example.com")
    for n in range(5):
        ok = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"])
        assert ok.status_code == 200, (n, ok.text)
        # Below 30 percent of the grant (30000 of 100000) only after the fourth job.
        assert notices(world, "low_balance") == (1 if n >= 3 else 0)
    assert notices(world, "credit_exhausted") == 1
    for _ in range(2):
        refused = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"])
        assert refused.status_code == 402
        error = refused.json()["error"]
        assert error["code"] == "credit_exhausted" and "add more" in error["message"] and error["price"] == PRICE
    assert notices(world, "low_balance") == 1 and notices(world, "credit_exhausted") == 1
    assert all(m.to == "ada@example.com" for m in world.mailer.sent if m.kind != "verify")

    # The operator adds paid credit: a paid ledger entry, and the notices start over.
    db = ["--db", world.settings.database]
    assert admin.main([*db, "add-credit", "--account-id", str(owner["account_id"]), "--usd", "0.1"]) == 0
    account = world.client.get("/v1/account", headers=owner["auth"]).json()
    assert account["credit"] == {"trial": 0, "paid": 100_000, "granted": {"trial": 5 * PRICE, "paid": 100_000}}
    assert world.client.get("/v1/ledger", headers=owner["auth"]).json()["entries"][0]["funding"] == "paid"
    for _ in range(5):
        assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"]).status_code == 200
    assert notices(world, "low_balance") == 2 and notices(world, "credit_exhausted") == 2
    assert admin.main([*db, "add-credit", "--account-id", "999", "--usd", "1"]) == 2


def test_the_daily_trial_spend_cap_pauses_trial_credit_until_midnight(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(daily_trial_spend_micro=PRICE + PRICE // 2))
    scripted(world)
    owner = world.sign_up("ada@example.com")
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"]).status_code == 200
    paused = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"])
    assert paused.status_code == 429 and paused.json()["error"]["code"] == "trial_credit_paused"
    assert int(paused.headers["retry-after"]) > 0
    # Paid credit still pays while trial credit is paused; the job takes what trial allowance is left first.
    world.store.credit(owner["key_id"], PRICE, "test", funding="paid")
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"]).status_code == 200
    world.advance(DAY)
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"]).status_code == 200


def test_a_job_that_costs_more_than_its_price_completes_and_is_flagged(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = build(tmp_path, billing=BillingSettings(mode="per_job", job_price_micro=100, class_prices=(("trace", 50_000),)))
    scripted(world)
    _, auth = world.operator_key(paid=1_000_000)
    cheap = world.client.post("/v1/answers", json={"prompt": SPLIT}, headers=auth)
    assert cheap.status_code == 200 and cheap.json()["charged"] == 100
    priced = world.client.post("/v1/answers", json={"prompt": AGREE, "task_class": "trace"}, headers=auth).json()
    assert priced["charged"] == 50_000
    report = world.app.state.billing.report(0)
    assert report["totals"]["jobs"] == 2 and report["totals"]["over_price_jobs"] == 1
    assert [item["receipt_id"] for item in report["over_price"]] == [cheap.json()["receipt_id"]]
    assert report["settlement"] == {}
    assert admin.main(["--db", world.settings.database, "billing-report", "--days", "7"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["totals"]["over_price_jobs"] == 1 and printed["totals"]["price_micro"] == 50_100


def test_contract_billing_is_unchanged(tmp_path: Path) -> None:
    world = build(tmp_path, billing=BillingSettings(mode="contract"))
    scripted(world)
    _, auth = world.operator_key(paid=1_000_000)
    body = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=auth).json()
    assert "pricing" not in body and "fee" in body


def test_a_rejected_settlement_gives_the_price_back_once_as_trial_credit(tmp_path: Path) -> None:
    world = build(tmp_path)
    scripted(world)
    owner = world.sign_up("ada@example.com")
    receipt = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"]).json()["receipt_id"]
    billing = world.app.state.billing
    for _ in range(2):  # the relayer may report the same rejection twice
        with world.store.database.begin(True) as con:
            assert billing.refund_rejected_in(con, receipt) is True
    account = world.client.get("/v1/account", headers=owner["auth"]).json()
    assert account["balance"] == 10_000_000 and account["credit"]["trial"] == 10_000_000
    assert billing.report(0)["totals"]["jobs"] == 0  # a refunded job is out of the margins
    with world.store.database.begin(True) as con:
        assert billing.refund_rejected_in(con, "rcpt_not_billed") is False


def test_a_pilot_price_and_cap_hold_for_every_key_of_the_account_and_leave_others_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A scoped pilot: the account pays its own price for every job, two keys (two batches) draw on one
    balance, the balance is a hard cap, nothing tops it up, and everybody else still pays the standard price."""
    world = build(
        tmp_path, signup=dev_signup(trial_credit_micro=1, keys_per_account=2), billing=BillingSettings(mode="per_job", job_price_micro=PRICE)
    )
    scripted(world)
    db = ["--db", world.settings.database]
    pilot, other = world.sign_up("buyer@example.com"), world.sign_up("someone@example.com")
    account = str(pilot["account_id"])
    second = world.client.post("/v1/keys", json={"label": "batch two"}, headers=pilot["auth"]).json()
    batch_two = {"Authorization": f"Bearer {second['api_key']}"}
    assert admin.main([*db, "set-terms", "--account-id", account, "--price-usd", "0.001", "--source", "L001 outreach"]) == 0
    assert "price=0.001000\tcustomer\tsource=L001 outreach" in capsys.readouterr().out
    assert admin.main([*db, "add-credit", "--account-id", account, "--usd", "0.0049"]) == 0
    # A job with no answer is not charged, at the pilot price either: its hold comes back whole.
    assert world.client.post("/v1/answers", json={"prompt": NOBODY}, headers=pilot["auth"]).json()["charged"] == 0
    # 4901 micro-dollars (4900 paid, 1 trial) cover four jobs at 1000, whichever key runs them; not a fifth.
    for auth in (pilot["auth"], batch_two, pilot["auth"], batch_two):
        body = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=auth).json()
        assert (body["charged"], body["price"]) == (1_000, 1_000), body
    refused = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=batch_two)
    assert refused.status_code == 402 and refused.json()["error"]["price"] == 1_000
    me = world.client.get("/v1/account", headers=batch_two).json()
    assert me["pricing"]["account_price"] == 1_000 and me["credit"]["paid"] + me["credit"]["trial"] < 1_000
    # Everyone else pays the standard price.
    assert admin.main([*db, "add-credit", "--account-id", str(other["account_id"]), "--usd", "1"]) == 0
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=other["auth"]).json()["charged"] == PRICE
    assert world.client.get("/v1/account", headers=other["auth"]).json()["pricing"]["account_price"] is None
    # Back to standard; and the terms refuse nonsense.
    assert admin.main([*db, "set-terms", "--account-id", account, "--standard-price"]) == 0
    assert "price=standard" in capsys.readouterr().out
    assert admin.main([*db, "set-terms", "--account-id", account, "--price-usd", "0"]) == 2
    assert admin.main([*db, "set-terms", "--account-id", "999", "--operator"]) == 2


def test_an_operator_wallet_is_never_counted_as_customer_traffic(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = build(tmp_path, billing=BillingSettings(mode="per_job", job_price_micro=PRICE))
    db = ["--db", world.settings.database]
    key_id, _ = world.operator_key(paid=10 * PRICE)
    assert not world.store.get_key(key_id).operator  # type: ignore[union-attr]
    assert admin.main([*db, "set-terms", "--key-id", str(key_id), "--operator", "--source", "engineering test"]) == 0
    row = world.store.get_key(key_id)
    assert row is not None and row.operator and row.source == "engineering test" and row.price_micro is None
    assert admin.main([*db, "list-keys"]) == 0
    assert f"{key_id}\tactive\t" in capsys.readouterr().out
    assert admin.main([*db, "set-terms", "--key-id", str(key_id), "--customer"]) == 0
    assert not world.store.get_key(key_id).operator  # type: ignore[union-attr]
