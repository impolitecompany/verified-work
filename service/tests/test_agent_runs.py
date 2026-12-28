"""Exercise the same write lock across independent connections, including a stale worker."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import database_url_for_test

from vw_service import agent_runs
from vw_service.agent_runs import RunTerms, finish_in, reserve_in, resume_in, status_in
from vw_service.answer_jobs import BEAT_SECONDS, STALE_SECONDS, AnswerJobs, Outcome
from vw_service.billing import Billing, Hold
from vw_service.config import BillingSettings, SignupSettings
from vw_service.db import Connection
from vw_service.errors import ApiError
from vw_service.store import Store


@pytest.mark.parametrize("postgres", [False, True])
def test_last_step_is_serial_and_failure_is_durable(tmp_path: Path, postgres: bool) -> None:
    target = database_url_for_test() if postgres else str(tmp_path / "run.sqlite3")
    if not target:
        pytest.skip("requires local PostgreSQL")
    clock = [1800000000]
    store = Store(target, clock=lambda: clock[0])
    billing = Billing(BillingSettings(mode="per_job", job_price_micro=3000), SignupSettings(), store, lambda _: None)
    jobs = AnswerJobs(store, billing, 1, watch=False)
    key_id, _ = store.create_key("paid")
    store.credit(key_id, 30000, "fixture", funding="paid")
    key = store.get_key(key_id)
    assert key
    wallet = key.wallet_id
    terms = RunTerms("run", 3000, 3000)
    stores = [Store(target) for _ in range(8)]

    def attempt(i: int) -> str:
        try:
            with stores[i].database.begin(True) as con:
                stores[i].debit_in(con, key_id, 3000, f"attempt-{i}")
                reserve_in(con, wallet, terms, f"job-{i}", f"retry-{i}", 3000, "draft")
                return f"job-{i}"
        except ApiError as error:
            return error.code

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(attempt, range(8)))
    assert outcomes.count("run_busy") == 7
    assert store.balance(key_id) == 27000
    job = next(x for x in outcomes if x.startswith("job-"))
    with store.database.begin(True) as con:
        assert status_in(con, wallet, "run")["held_micro"] == 3000
        finish_in(con, job, paid=True, uncertain=False)
        finish_in(con, job, paid=True, uncertain=False)
        assert status_in(con, wallet, "run")["spent_micro"] == 3000

    with store.database.begin(True) as con:
        store.debit_in(con, key_id, 3000, "hold:abandoned")
        hold = Hold(key_id, "hold:abandoned", 3000, 0, "draft", "answer")
        stale = jobs.open_in(con, route="agent", key_id=key_id, hold=hold)
        reserve_in(con, wallet, RunTerms("other", 9000, 3000), stale, "other-key", 3000, "draft")
    clock[0] += STALE_SECONDS + 1
    assert jobs.sweep() == 1 and jobs.sweep() == 0
    assert store.balance(key_id) == 27000
    with store.database.begin(True) as con:
        finish_in(con, stale, paid=True, uncertain=False)
        state = status_in(con, wallet, "other")
        assert state["paused"] and state["held_micro"] == state["spent_micro"] == 0
        with pytest.raises(ApiError, match="run_paused"):
            reserve_in(con, wallet, RunTerms("other", 9000, 3000), "next", "new-key", 3000, "draft")


@pytest.mark.parametrize("postgres", [False, True])
def test_a_job_whose_result_was_not_stored_is_ended_however_busy_the_process_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    target = database_url_for_test() if postgres else str(tmp_path / "run.sqlite3")
    if not target:
        pytest.skip("requires local PostgreSQL")
    clock = [1800000000]
    store = Store(target, clock=lambda: clock[0])
    billing = Billing(BillingSettings(mode="per_job", job_price_micro=3000), SignupSettings(), store, lambda _: None)
    jobs = AnswerJobs(store, billing, 10, watch=False)
    key_id, _ = store.create_key("paid")
    store.credit(key_id, 6000, "fixture", funding="paid")
    key = store.get_key(key_id)
    assert key

    def open_step(run: str, step: str) -> tuple[Hold, str]:
        opened: list[str] = []

        def then(con: Connection, hold: Hold) -> None:
            opened.append(jobs.open_in(con, route="agent", key_id=key_id, hold=hold))
            reserve_in(con, key.wallet_id, RunTerms(run, 6000, 3000), opened[0], step, 3000, "draft")

        return billing.hold(key, "draft", "answer", then=then), opened[0]

    def storage_down(*args: object, **kwargs: object) -> None:
        raise OSError("storage is down")

    release = threading.Event()

    def slow() -> Outcome:
        assert release.wait(30)
        return Outcome(200, {})

    busy_hold, busy = open_step("busy", "s-1")
    lost_hold, lost = open_step("lost", "s-2")
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(jobs.submit, route="agent", key_id=key_id, work=slow, hold=busy_hold, job_id=busy)
        with monkeypatch.context() as patch:
            patch.setattr(agent_runs, "finish_in", storage_down)
            with pytest.raises(ApiError, match="run_uncertain"):
                jobs.submit(route="agent", key_id=key_id, work=lambda: Outcome(200, {}), hold=lost_hold, job_id=lost)
        for _ in range(10):
            clock[0] += BEAT_SECONDS
            jobs.tick()
        still, ended = jobs.get(busy), jobs.get(lost)
        assert still and still.status == "running"
        assert ended and ended.status == "failed"
        assert store.balance(key_id) == 3000
        with store.database.begin(False) as con:
            assert status_in(con, key.wallet_id, "lost")["paused"] and not status_in(con, key.wallet_id, "busy")["paused"]
        release.set()
        assert waiting.result().status_code == 200


def test_only_an_idle_run_can_be_resumed_and_only_by_its_wallet(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "run.sqlite3"))
    billing = Billing(BillingSettings(mode="per_job", job_price_micro=3000), SignupSettings(), store, lambda _: None)
    AnswerJobs(store, billing, 1, watch=False)
    terms = RunTerms("run", 6000, 3000)
    with store.database.begin(True) as con:
        reserve_in(con, 1, terms, "job-1", "s-1", 3000, "draft")
        with pytest.raises(ApiError, match="run_busy"):
            resume_in(con, 1, "run", "job-1")
        finish_in(con, "job-1", paid=False, uncertain=True)
        with pytest.raises(ApiError, match="unknown_run"):
            resume_in(con, 2, "run", "job-1")
        assert status_in(con, 1, "run")["pause_id"] == "job-1"
        state, lifted = resume_in(con, 1, "run", "job-1")
        assert lifted and state["pause_id"] is None
        assert not state["paused"] and state["limit_micro"] == state["remaining_micro"] == 6000
        with pytest.raises(ApiError, match="agent_step_closed"):
            reserve_in(con, 1, terms, "job-2", "s-1", 3000, "draft")
        reserve_in(con, 1, terms, "job-3", "s-2", 3000, "draft")
        finish_in(con, "job-3", paid=False, uncertain=True)
        # The first request again, late: it was about another interruption.
        with pytest.raises(ApiError, match="stale_resume"):
            resume_in(con, 1, "run", "job-1")
        assert status_in(con, 1, "run")["pause_id"] == "job-3"
        assert resume_in(con, 1, "run", "job-3")[1] and not resume_in(con, 1, "run", "job-3")[1]
