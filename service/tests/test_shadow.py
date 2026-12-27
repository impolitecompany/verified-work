"""Shadow jobs and the savings dashboard on scripted models: accepted at once, compared in the background,
billed when they complete, labelled, deleted and expired; the queue limit; the dashboard's numbers."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from account_harness import DATA_KEY, build, dev_signup
from fastapi.testclient import TestClient
from vw_client.benchmark import wilson

from vw_service import admin
from vw_service.billing import ExecutionCost
from vw_service.checked import CheckedRun
from vw_service.config import BillingSettings, ShadowSettings
from vw_service.shadow import ShadowStore
from vw_service.store import DAY

AGREE, SPLIT, OTHER = "What is 6 * 7?", "Spell 42 in words.", "What is 2 + 2?"
SHADOW_PRICE = 4_000  # 0.004 USD


def world_for(tmp_path: Path, **kwargs: Any) -> Any:
    world = build(tmp_path, billing=BillingSettings(mode="per_job", job_price_micro=20_000, shadow_price_micro=SHADOW_PRICE), **kwargs)
    world.providers.script(AGREE, "42", "42")
    world.providers.script(SPLIT, "forty-two", "fourty two", "forty-two")
    world.providers.script(OTHER, "4", "4")
    return world


def shadow(world: Any, auth: dict[str, str], task: str, theirs: str, cost: str | None = "0.01", **extra: Any) -> dict[str, Any]:
    body = {"task": task, "their_answer": theirs} | ({"their_cost_usd": cost} if cost else {}) | extra
    accepted = world.client.post("/v1/shadow", json=body, headers=auth)
    assert accepted.status_code == 202, accepted.text
    done: dict[str, Any] = world.wait_shadow(accepted.json()["id"], auth)
    return done


def test_a_shadow_job_is_compared_billed_and_labelled(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    world = world_for(tmp_path)
    owner = world.sign_up("ada@example.com")
    with caplog.at_level(logging.INFO, logger="vw_service"):
        logging.getLogger("vw_service").propagate = True
        same = shadow(world, owner["auth"], AGREE, " 42 ", id="mine-1")
        differ = shadow(world, owner["auth"], SPLIT, "fourty two")
    assert "Spell 42" not in caplog.text and "fourty" not in caplog.text  # no content in logs
    assert same["status"] == "done" and same["agree"] is True and same["decided_by"] == "low_cost"
    assert same["external_id"] == "mine-1" and same["price"] == SHADOW_PRICE and same["our_answer"] == "42"
    assert differ["agree"] is False and differ["decided_by"] == "trusted" and differ["our_answer"] == "forty-two"
    assert world.client.get("/v1/account", headers=owner["auth"]).json()["balance"] == 10_000_000 - 2 * SHADOW_PRICE

    # By the customer's own id; a second job with that id is refused.
    assert world.client.get("/v1/shadow/mine-1", headers=owner["auth"]).json()["id"] == same["id"]
    dup = world.client.post("/v1/shadow", json={"task": AGREE, "their_answer": "42", "id": "mine-1"}, headers=owner["auth"])
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "duplicate_id"

    labelled = world.client.post(f"/v1/shadow/{differ['id']}/label", json={"label": "forty-two"}, headers=owner["auth"]).json()
    assert labelled["labelled"] is True and labelled["ours_correct"] is True and labelled["theirs_correct"] is False
    # Content is sealed at rest.
    with world.store.database.begin(False) as con:
        sealed = con.execute("SELECT sealed FROM shadow_jobs WHERE id = ?", (differ["id"],)).fetchone()[0]
    assert sealed.startswith("enc1:") and "fourty" not in sealed

    # Another account cannot see it.
    stranger = world.sign_up("grace@example.com")
    assert world.client.get(f"/v1/shadow/{same['id']}", headers=stranger["auth"]).status_code == 404


def test_deleting_and_expiry_remove_the_content_and_keep_the_counts(tmp_path: Path) -> None:
    world = world_for(tmp_path, shadow=ShadowSettings(retention_days=2))
    owner = world.sign_up("ada@example.com")
    first = shadow(world, owner["auth"], AGREE, "42")
    second = shadow(world, owner["auth"], OTHER, "5")
    deleted = world.client.delete(f"/v1/shadow/{first['id']}", headers=owner["auth"])
    assert deleted.json() == {"id": first["id"], "status": "deleted"}
    gone = world.client.get(f"/v1/shadow/{first['id']}", headers=owner["auth"]).json()
    assert gone["status"] == "deleted" and gone["their_answer"] is None and gone["our_answer"] is None and gone["agree"] is True
    late = world.client.post(f"/v1/shadow/{first['id']}/label", json={"label": "42"}, headers=owner["auth"])
    assert late.status_code == 409 and late.json()["error"]["code"] == "content_removed"
    world.advance(2 * DAY + 1)
    expired = world.client.get(f"/v1/shadow/{second['id']}", headers=owner["auth"]).json()
    assert expired["status"] == "expired" and expired["their_answer"] is None and expired["content_stored"] is False


def test_without_a_data_key_no_shadow_job_is_accepted(tmp_path: Path) -> None:
    world = world_for(tmp_path, cipher=None)
    key_id, auth = world.operator_key(paid=1_000_000)
    refused = world.client.post("/v1/shadow", json={"task": AGREE, "their_answer": "42"}, headers=auth)
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "shadow_storage_off"
    assert world.store.balance(key_id) == 1_000_000


class BlockingRunner:
    """Holds every job until released, so the queue can be filled."""

    mode = "test"

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.started = threading.Semaphore(0)

    def prepare(self, prompt: str, task_class: str | None, key_id: int | None) -> tuple[Any, str]:
        return None, task_class or "arith"

    def run(self, prepared: Any, prompt: str, task_class: str, key_id: int, *, kind: str, origin: str, pair_cap: int | None = None) -> CheckedRun:
        self.started.release()
        self.gate.wait(20)
        cost = ExecutionCost(model_nano=1_000, fee_micro=0, gas_nano=0)
        return CheckedRun(f"rcpt_{prompt}", "agreed", "42", "low_cost", task_class, cost, origin, None)


def test_a_full_shadow_queue_refuses_without_charging(tmp_path: Path) -> None:
    runner = BlockingRunner()
    world = world_for(tmp_path, shadow=ShadowSettings(workers=1, queue_max=2), runner=runner)
    key_id, auth = world.operator_key(paid=1_000_000)
    first = world.client.post("/v1/shadow", json={"task": "a", "their_answer": "42"}, headers=auth).json()
    assert runner.started.acquire(timeout=10)
    early = world.client.post(f"/v1/shadow/{first['id']}/label", json={"label": "42"}, headers=auth)
    assert early.status_code == 409 and early.json()["error"]["code"] == "not_finished"
    assert world.client.post("/v1/shadow", json={"task": "b", "their_answer": "42"}, headers=auth).status_code == 202
    full = world.client.post("/v1/shadow", json={"task": "c", "their_answer": "42"}, headers=auth)
    assert full.status_code == 429 and full.json()["error"]["code"] == "shadow_queue_full"
    assert world.store.balance(key_id) == 1_000_000 - 2 * SHADOW_PRICE
    runner.gate.set()
    assert world.wait_shadow(first["id"], auth)["agree"] is True
    world.wait_shadow("rcpt_b", auth)  # not an id: returns at once with a 404 body
    assert world.client.post("/v1/shadow", json={"task": "d", "their_answer": "42"}, headers=auth).status_code == 202


def test_the_dashboard_numbers_on_known_jobs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = world_for(tmp_path, signup=dev_signup(per_ip_per_day=50))
    owner = world.sign_up("ada@example.com")
    auth = owner["auth"]
    empty = world.client.get("/v1/dashboard", headers=auth).json()
    assert empty["accuracy"]["ours"]["rate"] is None and empty["accuracy"]["ours"]["interval_95"] is None
    assert "no labels" in empty["accuracy"]["note"]

    jobs = [shadow(world, auth, AGREE, "42"), shadow(world, auth, OTHER, "4"), shadow(world, auth, AGREE, "42", cost=None),
            shadow(world, auth, SPLIT, "fourty two")]  # fmt: skip
    world.client.post(f"/v1/shadow/{jobs[3]['id']}/label", json={"label": "forty-two"}, headers=auth)
    world.client.post(f"/v1/shadow/{jobs[0]['id']}/label", json={"label": "42"}, headers=auth)
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=auth).status_code == 200

    data = world.client.get("/v1/dashboard", params={"days": 7}, headers=auth).json()
    assert data["period_days"] == 7 and data["jobs"] == {"answers": 1, "shadow_jobs": 4, "shadow_jobs_done": 4}
    # Savings only over the three jobs with a reported cost: 3 x 0.01 against 3 x 0.004.
    cost = data["cost"]
    assert cost["shadow_jobs_with_reported_cost"] == 3 and cost["their_reported_cost_usd"] == "0.030000000"
    assert cost["our_price_usd"] == "0.012000000" and cost["savings_usd"] == "0.018000000"
    assert cost["savings_per_job_usd"] == "0.006000000"
    assert cost["billed_usd"] == "0.036000" and "our_execution_cost_usd" not in cost
    assert data["agreement"] == data["agreement"] | {"compared": 4, "agreed": 3, "rate": 0.75}
    rungs = data["escalation"]["by_rung"]
    assert data["escalation"]["jobs"] == 5 and rungs["low_cost"]["jobs"] == 4 and rungs["trusted"]["jobs"] == 1
    accuracy = data["accuracy"]
    assert accuracy["labelled"] == 2 and accuracy["sample_too_small"] is True
    assert accuracy["ours"]["correct"] == 2 and accuracy["theirs"]["correct"] == 1
    assert accuracy["ours"]["interval_95"] == pytest.approx(list(wilson(2, 2)), abs=1e-4)
    assert accuracy["theirs"]["interval_95"] == pytest.approx(list(wilson(1, 2)), abs=1e-4)
    changed = data["recent_changed_answers"]
    assert [(c["their_answer"], c["our_answer"], c["label"]) for c in changed] == [("fourty two", "forty-two", "forty-two")]
    credit = data["credit"]
    assert credit["spent_in_period_usd"] == "0.036000" and credit["trial_usd"] == "9.964000" and credit["paid_usd"] == "0.000000"
    assert credit["burn_per_day_usd"] == "0.005143"
    assert world.client.get("/v1/dashboard", params={"days": 5}, headers=auth).status_code == 422

    page = world.client.get("/dashboard", headers=auth)
    assert page.status_code == 200 and "<script" not in page.text and "src=" not in page.text and "0.018000000" in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]
    login = TestClient(world.app, base_url="https://svc.test").get("/dashboard")
    assert "<form" in login.text
    posted = world.client.post("/dashboard", data={"key": owner["api_key"], "days": "30"}, headers={"Origin": "https://svc.test"})
    assert posted.status_code == 200 and "last 30 days" in posted.text and owner["api_key"] not in posted.text

    # The operator's view adds the execution cost.
    assert admin.main(["--db", world.settings.database, "dashboard", "--account-id", str(owner["account_id"]), "--days", "7"]) == 0
    operator = json.loads(capsys.readouterr().out)
    assert "our_execution_cost_usd" in operator["cost"] and "margin_usd" in operator["cost"]


def test_a_restart_fails_interrupted_shadow_jobs_and_gives_their_holds_back(tmp_path: Path) -> None:
    world = world_for(tmp_path)
    owner = world.sign_up("ada@example.com")
    key = world.store.get_key(owner["key_id"])
    billing, shadows = world.app.state.billing, world.app.state.shadows
    # Two jobs accepted and held, whose process then stopped: one before it ran, one after it was billed.
    queued_hold = billing.hold(key, "default", "shadow")
    queued = shadows.create(key.id, None, "default", None, queued_hold.price, {"task": "t", "their_answer": "a"}, queued_hold.reference)
    billed_hold = billing.hold(key, "default", "shadow")
    billed = shadows.create(key.id, None, "default", None, billed_hold.price, {"task": "u", "their_answer": "b"}, billed_hold.reference)
    billing.record(billed_hold, "rcpt_billed", "low_cost", ExecutionCost(1_000, 0, 0))
    assert world.store.get_key(key.id).trial_micro == 10_000_000 - 2 * SHADOW_PRICE

    for _ in range(2):  # a second restart gives nothing back twice
        ShadowStore(world.store, DATA_KEY, 30)
    after = world.store.get_key(key.id)
    assert after.balance_micro == 10_000_000 - SHADOW_PRICE and after.trial_micro == 10_000_000 - SHADOW_PRICE
    rows = {row.id: row for row in shadows.rows([key.id], 0)}
    assert rows[queued].status == "failed" and rows[queued].price_micro == 0
    assert rows[billed].status == "failed" and rows[billed].price_micro == SHADOW_PRICE


def test_a_job_a_sweep_already_ended_is_neither_stored_nor_billed(tmp_path: Path) -> None:
    world = world_for(tmp_path)
    owner = world.sign_up("ada@example.com")
    key = world.store.get_key(owner["key_id"])
    billing, shadows = world.app.state.billing, world.app.state.shadows

    def held(answer: str) -> tuple[Any, str]:
        hold = billing.hold(key, "default", "shadow")
        return hold, shadows.create(key.id, None, "default", None, hold.price, {"task": "t", "their_answer": answer}, hold.reference)

    def finish(hold: Any, shadow_id: str) -> bool:
        return bool(shadows.finish(
            shadow_id, status="done", agree=True, decided_by="low_cost", receipt_id="rcpt_" + shadow_id, settlement_ref=None,
            price=hold.price, cost_nano=1, our_answer="a",
            bill=lambda con: billing.record_in(con, hold, "rcpt_" + shadow_id, "low_cost", ExecutionCost(1_000, 0, 0)),
        ))  # fmt: skip

    hold, late = held("a")
    deleted_hold, deleted = held("b")
    shadows.delete(deleted)
    ShadowStore(world.store, DATA_KEY, 30)  # this process was taken for dead; it then finishes its job
    assert not finish(hold, late) and not finish(deleted_hold, deleted)
    assert world.store.get_key(key.id).balance_micro == 10_000_000
    row = shadows.get(late)
    assert row.status == "failed" and row.price_micro == 0 and row.receipt_id is None
    assert shadows.get(deleted).status == "deleted"
    hold, in_time = held("c")
    assert finish(hold, in_time) and not finish(hold, in_time)
    assert world.store.get_key(key.id).balance_micro == 10_000_000 - SHADOW_PRICE


CASES = [  # (answer, label) pairs where a generic canonical form and a task rule can disagree
    ("1,000.00", "1000"), ("1000.004", "1000"), ("$12.50", "12.5"), ("12.6", "12.5"), ("Forty Two", "forty two"),
    (" sku-0042 ", "SKU-0042"), ("sku-9", "SKU-0042"), ("", "0"), ("abc", "1"),
]
RULES = [
    {"rule": "numeric", "tolerance": "0.01"}, {"rule": "exact"}, {"rule": "casefold"},
    {"rule": "catalog", "catalog": ["SKU-0042", "SKU-0043"]},
]


@pytest.mark.parametrize("scoring", RULES)
def test_shadow_scoring_gives_the_benchmark_verdict_on_every_case(scoring: dict[str, Any]) -> None:
    from vw_service.shadow import scorer, shadow_task

    task, compare = shadow_task(scoring), scorer(scoring)
    for answer, label in CASES:
        canon_answer, canon_label = task.canonical(answer), task.canonical(label)
        benchmark = canon_answer is not None and canon_label is not None and task.correct(canon_answer, canon_label)
        assert compare(answer, label) is benchmark, (scoring, answer, label)


def test_a_shadow_job_with_a_rule_is_compared_and_labelled_by_that_rule(tmp_path: Path) -> None:
    world = world_for(tmp_path)
    owner = world.sign_up("ada@example.com")
    numeric = {"rule": "numeric", "tolerance": "0.01"}
    job = shadow(world, owner["auth"], AGREE, "42.00", scoring=numeric)  # ours is "42"
    assert job["agree"] is True and job["scoring"] == numeric
    assert shadow(world, owner["auth"], AGREE, "42.00")["agree"] is False  # the generic comparison differs
    labelled = world.client.post(f"/v1/shadow/{job['id']}/label", json={"label": "42.004"}, headers=owner["auth"]).json()
    assert labelled["ours_correct"] is True and labelled["theirs_correct"] is True
    bad = world.client.post(
        "/v1/shadow", json={"task": AGREE, "their_answer": "42", "scoring": {"rule": "catalog"}}, headers=owner["auth"]
    )
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "bad_scoring"
    assert world.client.get("/v1/account", headers=owner["auth"]).json()["balance"] == 10_000_000 - 2 * SHADOW_PRICE
