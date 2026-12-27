"""`Idempotency-Key` on POST /v1/answers: a request sent again is the job it started the first time, charged once.
And the hold is written with the job it pays for, so a process that dies between the two leaves nothing held."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from account_harness import PRICE, World
from test_answer_deadline import AGREE, SLOW, job_costs, poll_until_done, world_with_gate

from vw_service.admin import main as admin
from vw_service.answer_jobs import KEEP_SECONDS, STALE_SECONDS, AnswerJobs
from vw_service.store import DAY

FULL = 10_000_000


def ask(world: World, auth: dict[str, str], prompt: str, key: str | None = "order-1", **extra: Any) -> Any:
    headers = auth if key is None else auth | {"Idempotency-Key": key}
    return world.client.post("/v1/answers", json={"prompt": prompt} | extra, headers=headers)


def rows(world: World, table: str) -> int:
    with world.store.database.begin(False) as con:
        return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_a_retry_after_a_lost_response_gets_the_first_answer_and_is_charged_once(tmp_path: Path) -> None:
    world, _ = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    first = ask(world, owner["auth"], AGREE)
    again = ask(world, owner["auth"], AGREE)
    assert first.status_code == again.status_code == 200 and again.json() == first.json()
    assert "idempotency-replayed" not in first.headers and again.headers["idempotency-replayed"] == "true"
    assert world.store.balance(owner["key_id"]) == FULL - PRICE and job_costs(world) == 1 and rows(world, "answer_jobs") == 1
    # Without a key, and with another key, it is another job.
    assert ask(world, owner["auth"], AGREE, None).status_code == ask(world, owner["auth"], AGREE, "order-2").status_code == 200
    assert world.store.balance(owner["key_id"]) == FULL - 3 * PRICE


def test_a_retry_while_the_job_runs_polls_the_same_job(tmp_path: Path) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    with ThreadPoolExecutor(8) as pool:  # the same request eight times at once
        sent = list(pool.map(lambda _: ask(world, owner["auth"], SLOW), range(8)))
    assert {r.status_code for r in sent} == {202} and len({r.json()["id"] for r in sent}) == 1
    assert world.store.balance(owner["key_id"]) == FULL - PRICE and rows(world, "answer_jobs") == 1
    providers.gate.set()
    done = poll_until_done(world, sent[0].json()["poll_url"], owner["auth"])
    assert done.json()["charged"] == PRICE and ask(world, owner["auth"], SLOW).json() == done.json()
    assert world.store.balance(owner["key_id"]) == FULL - PRICE and job_costs(world) == 1


def test_the_last_of_the_credit_buys_one_job_and_its_retry_is_not_refused(tmp_path: Path) -> None:
    world, _ = world_with_gate(tmp_path)
    _, auth = world.operator_key(paid=PRICE)
    assert ask(world, auth, AGREE).status_code == ask(world, auth, AGREE).status_code == 200
    assert ask(world, auth, AGREE, "order-2").status_code == 402


def test_a_key_is_for_one_request_and_one_account(tmp_path: Path) -> None:
    world, _ = world_with_gate(tmp_path)
    ada, bob = world.sign_up("ada@example.com"), world.sign_up("bob@example.com")
    first = ask(world, ada["auth"], AGREE)
    for changed in (ask(world, ada["auth"], "something else"), ask(world, ada["auth"], AGREE, task_class="default")):
        assert changed.status_code == 422 and changed.json()["error"]["code"] == "idempotency_key_reused"
    assert world.store.balance(ada["key_id"]) == FULL - PRICE
    others = ask(world, bob["auth"], AGREE)
    assert others.status_code == 200 and others.json()["receipt_id"] != first.json()["receipt_id"]
    assert world.store.balance(bob["key_id"]) == FULL - PRICE
    for bad in ("", "a b", "x" * 201):
        refused = ask(world, ada["auth"], AGREE, bad)
        assert refused.status_code == 400 and refused.json()["error"]["code"] == "bad_idempotency_key"


def test_a_job_that_ended_in_an_error_gives_its_key_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    pending = ask(world, owner["auth"], SLOW)
    assert pending.status_code == 202
    world.app.state.answer_jobs.close()  # its process dies
    world.advance(STALE_SECONDS + 1)
    AnswerJobs(world.store, world.app.state.billing, 1.0, watch=False)
    assert world.client.get(pending.json()["poll_url"], headers=owner["auth"]).json()["error"]["code"] == "job_interrupted"
    assert world.store.balance(owner["key_id"]) == FULL
    providers.gate.set()
    retried = ask(world, owner["auth"], SLOW)
    if retried.status_code == 202:
        retried = poll_until_done(world, retried.json()["poll_url"], owner["auth"])
    assert retried.status_code == 200 and retried.json()["charged"] == PRICE
    assert world.store.balance(owner["key_id"]) == FULL - PRICE and job_costs(world) == 1


def test_a_key_is_free_again_once_its_result_is_gone(tmp_path: Path) -> None:
    world, _ = world_with_gate(tmp_path)
    _, auth = world.operator_key(paid=5 * PRICE)
    first = ask(world, auth, AGREE).json()["receipt_id"]
    world.advance(KEEP_SECONDS + DAY)
    world.app.state.answer_jobs.sweep()
    assert ask(world, auth, AGREE).json()["receipt_id"] != first


class Killed(BaseException):
    pass


@pytest.mark.parametrize("path", ["answers", "shadow"])
def test_a_process_killed_while_it_opens_the_job_leaves_nothing_held(
    path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _ = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")

    def die(*_: Any, **__: Any) -> str:
        raise Killed

    target, name = (world.app.state.answer_jobs, "open_in") if path == "answers" else (world.app.state.shadows, "create_in")
    monkeypatch.setattr(target, name, die)
    body = {"prompt": AGREE} if path == "answers" else {"task": AGREE, "their_answer": "42"}
    with pytest.raises(BaseException) as caught:
        world.client.post(f"/v1/{path}", json=body, headers=owner["auth"])
    assert "Killed" in repr(caught.value)
    key = world.store.get_key(owner["key_id"])
    assert key is not None and key.balance_micro == key.trial_micro == FULL
    assert world.app.state.billing.unresolved_holds(older_than=-1) == []


def test_the_same_shadow_id_sent_at_once_is_one_job(tmp_path: Path) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    body = {"task": SLOW, "their_answer": "42", "id": "row-1"}
    with ThreadPoolExecutor(6) as pool:
        sent = list(pool.map(lambda _: world.client.post("/v1/shadow", json=body, headers=owner["auth"]), range(6)))
    assert sorted(r.status_code for r in sent) == [202] + [409] * 5
    assert world.store.balance(owner["key_id"]) == FULL - PRICE
    providers.gate.set()


def test_unresolved_holds_lists_only_money_nothing_accounts_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    billing = world.app.state.billing
    assert ask(world, owner["auth"], AGREE).status_code == 200  # kept as its price
    assert ask(world, owner["auth"], "not scripted", "other").json()["charged"] == 0  # given back
    assert ask(world, owner["auth"], SLOW, "slow").status_code == 202  # its job is running
    key = world.store.get_key(owner["key_id"])
    assert key is not None
    lost = billing.hold(key, "default", "answer")  # what the service did before: a hold and then a crash
    before = world.store.ledger_detail(owner["key_id"])
    assert billing.unresolved_holds() == []  # too recent to say
    found = billing.unresolved_holds(older_than=-1)
    assert [(h["reference"], h["price_micro"], h["trial_micro"], h["job"]) for h in found] == [(lost.reference, PRICE, PRICE, None)]
    assert world.store.ledger_detail(owner["key_id"]) == before  # it reads only
    capsys.readouterr()
    target = getattr(world.store.database, "path", None)
    if target is not None:  # the command itself, on the SQLite file: the hold is hours old on the real clock or not yet
        assert admin(["--db", str(target), "unresolved-holds"]) == 0
        assert set(json.loads(capsys.readouterr().out)) == {"count", "price_micro", "holds"}
    providers.gate.set()
