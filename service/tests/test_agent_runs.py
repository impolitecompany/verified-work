"""Exercise the same write lock across independent connections, including a stale worker."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import database_url_for_test

from vw_service.agent_runs import RunTerms, finish_in, reserve_in, status_in
from vw_service.answer_jobs import STALE_SECONDS, AnswerJobs
from vw_service.billing import Billing
from vw_service.config import BillingSettings, SignupSettings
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
        from vw_service.billing import Hold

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
