"""Free benchmarks (the default price is 0): a number of runs per account, counted across all its keys, and a
daily ceiling on what all free runs together may spend, past which new runs are refused until the next UTC
day. The paid flow (a nonzero price) is covered in test_benchmarks.py."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_benchmarks import KEY, Bench, make, setup_for
from vw_client.benchmark_demo import demo_set

from vw_service.app import create_app
from vw_service.benchmarks import BenchmarkCancelled, BenchmarkStore
from vw_service.config import BenchmarkSettings, Settings
from vw_service.store import DAY, Store

USD = 10**9  # nano-dollars


def account_keys(bench: Bench, count: int) -> list[dict[str, str]]:
    """`count` keys of one account."""
    with bench.store.database.begin(True) as con:
        account_id = int(con.execute(
            "INSERT INTO accounts (email_key, contact, created_at) VALUES (?, '', 0) RETURNING id", (uuid.uuid4().hex,)
        ).fetchone()[0])  # fmt: skip
    auths = []
    for n in range(count):
        key_id, raw = bench.store.create_key(f"k{n}", account_id)
        if n == 0:
            with bench.store.database.begin(True) as con:
                con.execute("UPDATE accounts SET wallet_key_id = ? WHERE id = ?", (key_id, account_id))
        auths.append({"Authorization": f"Bearer {raw}"})
    return auths


def test_the_default_is_free() -> None:
    assert (
        BenchmarkSettings().price_micro == 0
        and BenchmarkSettings().free
        and BenchmarkSettings().free_runs_per_account == 3
    )


def test_free_runs_are_counted_per_account_across_its_keys(tmp_path: Path) -> None:
    bench = make(tmp_path, price_micro=0, free_runs_per_account=2, free_daily_spend_nano=1_000 * USD)
    first, second = account_keys(bench, 2)
    info = bench.client.get("/v1/info").json()["benchmark"]
    assert info["free"]["runs_per_account"] == 2 and info["payment"] == "free: no payment"
    one = bench.client.post("/v1/benchmarks", json=bench.body(count=10), headers=first)
    assert one.status_code == 202, one.text
    assert one.json()["free"] is True and one.json()["free_runs_left"] == 1 and one.json()["price_usd"] == "0.000000"
    assert bench.client.post("/v1/benchmarks", json=bench.body(count=10), headers=second).json()["free_runs_left"] == 0
    used = bench.client.post("/v1/benchmarks", json=bench.body(count=10), headers=first)
    assert used.status_code == 402 and used.json()["error"]["code"] == "free_benchmarks_used"
    # Over 100 examples is still refused, free or not.
    oversized = bench.body()
    oversized["examples"] = oversized["examples"] * 2
    assert bench.client.post("/v1/benchmarks", json=oversized, headers=account_keys(bench, 1)[0]).status_code == 422
    # Every key of the account lists both runs, newest first, without reports.
    listed = bench.client.get("/v1/benchmarks", headers=second).json()["benchmarks"]
    assert len(listed) == 2 and all(item["free"] and item["report_available"] for item in listed)
    assert listed[0]["created_at"] >= listed[1]["created_at"] and "report" not in listed[0]
    # Either key of the account may read a run.
    assert bench.client.get(one.json()["status_url"], headers=second).json()["status"] == "done"
    stats = bench.client.app.state.benchmarks.stats()  # type: ignore[attr-defined]
    assert stats["free"]["runs"] == 2


def test_the_daily_ceiling_refuses_new_free_runs_until_the_next_day(tmp_path: Path) -> None:
    # The ceiling equals one run's budget (5 USD): the first run fits, then what it spent leaves too little.
    bench = make(tmp_path, price_micro=0, free_runs_per_account=10, free_daily_spend_nano=5 * USD)
    _, auth = bench.key()
    assert bench.client.post("/v1/benchmarks", json=bench.body(count=10), headers=auth).status_code == 202
    full = bench.client.post("/v1/benchmarks", json=bench.body(count=10), headers=account_keys(bench, 1)[0])
    assert full.status_code == 429 and full.json()["error"]["code"] == "free_benchmark_capacity"
    assert 0 < int(full.headers["retry-after"]) <= DAY
    bench.clock[0] += DAY
    assert bench.client.post("/v1/benchmarks", json=bench.body(count=10), headers=auth).status_code == 202


def test_a_deleted_free_run_counts_at_its_budget_until_it_has_stopped(tmp_path: Path) -> None:
    bench = make(tmp_path, price_micro=0)
    key_id, _ = bench.key()
    db = bench.db
    first, _ = db.create_free(key_id, [key_id], 10, 5 * USD, 10, 6 * USD)
    assert first is not None
    db.progress(first, 1, 1 * USD)
    assert db.delete(first)
    # Deleted, but the run has not stopped: it still holds its whole budget of the day's ceiling.
    assert db.create_free(key_id, [key_id], 10, 2 * USD, 10, 6 * USD) == (None, "daily_cap")
    with pytest.raises(BenchmarkCancelled):
        db.progress(first, 2, 2 * USD)
    db.stopped(first, 2 * USD)
    # Stopped: it counts at what it spent (2 of 6), so a 4 USD run fits.
    later, _ = db.create_free(key_id, [key_id], 10, 4 * USD, 10, 6 * USD)
    assert later is not None
    with bench.store.database.begin(False) as con:
        row = con.execute("SELECT status, spent_nano, stopped_at FROM benchmarks WHERE id = ?", (first,)).fetchone()
    assert str(row[0]) == "deleted" and int(row[1]) == 2 * USD and row[2] is not None


def test_deleting_a_running_benchmark_cancels_it(tmp_path: Path) -> None:
    demo, calls = demo_set("orders"), []
    setup = setup_for(demo, KEY, calls)
    settings = Settings(db_path=str(tmp_path / "cancel.sqlite3"), benchmark=BenchmarkSettings(price_micro=0))
    store = Store(settings.database)
    bench = Bench(TestClient(create_app(settings, providers=None, store=store, benchmark=setup)), store, settings, demo, [0.0], calls)
    _, auth = bench.key()
    models = setup.models

    def delete_when_started(task: Any, examples: Any) -> Any:
        with bench.store.database.begin(True) as con:
            open_ids = [str(r[0]) for r in con.execute("SELECT id FROM benchmarks WHERE status = 'running'").fetchall()]
        for benchmark_id in open_ids:
            bench.db.delete(benchmark_id)
        return models(task, examples)

    setup.models = delete_when_started
    queued = bench.client.post("/v1/benchmarks", json=bench.body(count=20), headers=auth).json()
    status = bench.client.get(queued["status_url"], headers=auth).json()
    assert status["status"] == "deleted" and status["report"] is None
    with bench.store.database.begin(False) as con:
        row = con.execute("SELECT examples_done, spent_nano, stopped_at FROM benchmarks WHERE id = ?", (queued["id"],)).fetchone()
    # Stopped after the first example, with what it spent recorded.
    assert int(row[0]) == 0 and int(row[1]) > 0 and row[2] is not None


def test_a_failed_free_run_that_spent_counts_and_a_restart_counts_at_the_budget(tmp_path: Path) -> None:
    bench = make(tmp_path, price_micro=0)
    key_id, _ = bench.key()
    db = bench.db
    nothing, _ = db.create_free(key_id, [key_id], 10, 1 * USD, 10, 100 * USD)
    spent, _ = db.create_free(key_id, [key_id], 10, 1 * USD, 10, 100 * USD)
    assert nothing and spent
    db.fail(nothing, "RuntimeError")
    db.stopped(nothing, 0)
    db.fail(spent, "RuntimeError")
    db.stopped(spent, 300_000_000)
    assert db.free_runs_used([key_id]) == 1  # the failure that spent nothing is not a run
    open_run, _ = db.create_free(key_id, [key_id], 10, 3 * USD, 10, 100 * USD)
    assert open_run
    BenchmarkStore(bench.store.database, bench.store.now, KEY, 30)  # a restart
    with bench.store.database.begin(False) as con:
        row = con.execute("SELECT status, spent_nano, stopped_at FROM benchmarks WHERE id = ?", (open_run,)).fetchone()
    assert str(row[0]) == "failed" and int(row[1]) == 3 * USD and row[2] is not None
    assert db.free_runs_used([key_id]) == 2
