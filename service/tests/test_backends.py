"""The storage layer on both engines.

Every test that takes `any_store` runs once on SQLite and once on Postgres, with the same SQL. The
Postgres runs need a server: start the tests with VW_TEST_POSTGRES_URL naming one you run locally
(a superuser URL; each test creates and drops its own database). Without it they are skipped.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeProviders, MakeService

from vw_service.admin import main as admin_main
from vw_service.config import ConfigError, Settings
from vw_service.db import (
    ADVISORY_LOCK_ID,
    DatabaseError,
    PostgresDatabase,
    SqliteDatabase,
    database_kind,
    open_database,
    to_postgres,
)
from vw_service.store import Store

DAY = 86_400
LIMITS = {"daily_cap": 200, "window_cap": 1_000, "window_days": 30}
PASSED = [("low-a", True), ("low-b", True)]


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.time = start

    def __call__(self) -> float:
        return self.time


@pytest.fixture(scope="session")
def postgres_server() -> str:
    url = os.environ.get("VW_TEST_POSTGRES_URL", "").strip()
    if not url:
        pytest.skip("no Postgres server: set VW_TEST_POSTGRES_URL to one you run locally")
    import psycopg

    try:
        psycopg.connect(url, autocommit=True, connect_timeout=3).close()
    except psycopg.Error as error:
        pytest.skip(f"Postgres server not reachable: {type(error).__name__}")
    return url


@pytest.fixture
def postgres_url(postgres_server: str) -> Iterator[str]:
    """A fresh, empty database on the test server, dropped afterwards."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    name = "vwtest_" + uuid.uuid4().hex[:16]
    with psycopg.connect(postgres_server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    fields = conninfo_to_dict(postgres_server) | {"dbname": name}
    try:
        yield "postgresql://{user}:{password}@{host}:{port}/{dbname}".format(**fields)
    finally:
        with psycopg.connect(make_conninfo(postgres_server), autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


StoreFactory = Callable[..., Store]


@pytest.fixture(params=["sqlite", "postgres"])
def open_any(request: pytest.FixtureRequest, tmp_path: Path) -> StoreFactory:
    """Opens a new `Store` object on the test's one database; call it twice for two "processes"."""
    if request.param == "postgres":
        target = request.getfixturevalue("postgres_url")
    else:
        target = str(tmp_path / "backend.sqlite3")
    return lambda clock=None: Store(target, clock) if clock else Store(target)


@pytest.fixture
def any_store(open_any: StoreFactory) -> Store:
    return open_any()


# ---- the same behaviour on both engines ----------------------------------------------------


def test_keys_and_ledger(any_store: Store) -> None:
    store = any_store
    assert store.ping() and store.kind in ("sqlite", "postgres")
    first, raw = store.create_key("first")
    second, _ = store.create_key("second")
    assert second == first + 1 and raw.startswith("vwk_")
    found = store.find_key(raw)
    assert found is not None and found.id == first and found.label == "first" and found.balance_micro == 0
    assert store.find_key("vwk_wrong") is None and store.get_key(999) is None

    # Amounts above 32 bits: Postgres INTEGER would overflow at about 2147 USD.
    assert store.credit(first, 5_000_000_000, "big") == 5_000_000_000
    assert store.debit(first, 20_200, "rcpt_1") and store.debit(first, 6_000, "baseline:eval_1:0")
    assert not store.debit(first, 5_000_000_000, "too much")  # never overdrawn, nothing written
    assert store.balance(first) == 5_000_000_000 - 26_200
    assert store.ledger_entries(first) == [
        ("credit", 5_000_000_000, "big"),
        ("debit", -20_200, "rcpt_1"),
        ("debit", -6_000, "baseline:eval_1:0"),
    ]
    with pytest.raises(KeyError):
        store.credit(999, 1, "nobody")
    with pytest.raises(ValueError):
        store.debit(first, 0, "nothing")

    store.save_receipt("rcpt_1", first, "agreed", 20_200, {"answer": "4", "nested": {"n": 1}})
    store.save_receipt("rcpt_t", None, "resolved", 0, {"answer": "5"})
    owner, body = store.get_receipt("rcpt_1") or (0, {})
    assert owner == first and body["answer"] == "4" and body["nested"] == {"n": 1} and body["created_at"] > 0
    assert (store.get_receipt("rcpt_t") or (1, {}))[0] is None and store.get_receipt("rcpt_none") is None
    usage = store.usage(first)
    assert usage["by_status"] == {"agreed": 1, "resolved": 0, "no_answer": 0}
    assert (usage["credited_total"], usage["charged_total"], usage["baseline_charged_total"]) == (
        5_000_000_000,
        26_200,
        6_000,
    )

    assert [(key.id, revoked) for key, revoked in store.list_keys()] == [(first, False), (second, False)]
    assert store.revoke_key(first) and not store.revoke_key(first) and not store.revoke_key(999)
    assert store.find_key(raw) is None
    assert [(key.id, revoked) for key, revoked in store.list_keys()] == [(first, True), (second, False)]


def test_evaluations_windows_and_spend(any_store: Store, open_any: StoreFactory) -> None:
    store = any_store
    key_id, _ = store.create_key("k")
    store.create_evaluation("eval_1", key_id, 3)
    store.create_evaluation("eval_2", None, 1)
    store.update_evaluation("eval_1", status="running", items_done=1)
    store.update_evaluation("eval_1", status="done", items_done=3, result={"summary": {"evaluated": 3}})
    store.update_evaluation("eval_1", status="done", items_done=3)  # a NULL result keeps the stored one
    row = store.get_evaluation("eval_1")
    assert row is not None and (row.status, row.items_done, row.key_id) == ("done", 3, key_id)
    assert row.result == {"summary": {"evaluated": 3}} and row.finished_at is not None and row.error is None
    assert store.fail_interrupted_evaluations() == 1  # eval_2 was still queued
    failed = store.get_evaluation("eval_2")
    assert failed is not None and failed.status == "failed" and failed.key_id is None
    assert store.get_evaluation("eval_none") is None

    assert [store.window_hit("ip", "subject", 60, 3) for _ in range(5)] == [True, True, True, False, False]
    assert store.window_hit("trial", "subject", DAY, 5, 4) and not store.window_hit("trial", "subject", DAY, 5, 2)
    assert store.window_count("trial", "subject", DAY) == 4 and store.window_count("trial", "other", DAY) == 0
    assert not store.window_hit("trial", "subject", DAY, 5, 0)

    store.spend_add("trial", 3_000_000_000)  # 3 USD in nano-dollars, above 32 bits
    store.spend_add("trial", 400_000)
    store.spend_add("trial", 0)
    assert store.spend_today("trial") == 3_000_400_000 and store.spend_today("live") == 0
    # A second process on the same database sees all of it.
    other = open_any()
    assert other.spend_today("trial") == 3_000_400_000 and other.window_count("trial", "subject", DAY) == 4
    assert other.balance(key_id) == 0


def test_training_evidence_caps_window_and_revocation(open_any: StoreFactory) -> None:
    clock = Clock()
    store = open_any(clock)
    key_id, other_id = store.create_key("a")[0], store.create_key("b")[0]
    record = store.train_record
    assert sum(record(key_id, "default", ("low-b", "low-a"), True, PASSED, **LIMITS) for _ in range(250)) == 200
    assert record(other_id, "default", ("low-a", "low-c"), False, [("low-a", True), ("low-c", False)], **LIMITS)
    pairs, providers = store.train_rows("default", 30)
    assert pairs == [(key_id, "low-a", "low-b", 200, 200), (other_id, "low-a", "low-c", 1, 0)]
    assert providers == [
        (key_id, "low-a", 200, 200),
        (key_id, "low-b", 200, 200),
        (other_id, "low-a", 1, 1),
        (other_id, "low-c", 1, 0),
    ]
    assert store.train_rows("arith", 30) == ([], [])

    for _ in range(6):  # the window cap: 1000 jobs in 30 days, however they are spread
        clock.time += DAY
        for _ in range(200):
            record(key_id, "default", ("low-a", "low-b"), True, PASSED, **LIMITS)
    assert store.train_rows("default", 30)[0][0] == (key_id, "low-a", "low-b", 1_000, 1_000)

    assert store.revoke_key(key_id)  # revoked: read out at once, rows kept
    assert store.train_rows("default", 30) == (
        [(other_id, "low-a", "low-c", 1, 0)],
        [(other_id, "low-a", 1, 1), (other_id, "low-c", 1, 0)],
    )
    assert len(store.train_dump()) > 3

    clock.time += 30 * DAY  # everything recorded so far is now outside the window
    assert store.train_rows("default", 30) == ([], [])
    assert record(other_id, "default", ("low-a", "low-c"), True, [], **LIMITS)
    day = store.day_number()
    assert store.train_dump() == [
        ("evidence_pairs", other_id, "default", day, "low-a", "low-c", 1, 1),
        ("evidence_days", other_id, "default", day, 1),
    ]


def test_writers_in_two_processes_cannot_exceed_a_limit(open_any: StoreFactory) -> None:
    """Check-then-write runs under one writer at a time, across separate connections."""
    stores = [open_any(), open_any()]
    key_id, _ = stores[0].create_key("k")
    stores[0].credit(key_id, 50 * 1_000, "funds")
    results: dict[str, list[bool]] = {"window": [], "train": [], "debit": []}
    lock = threading.Lock()

    def work(store: Store) -> None:
        for index in range(40):
            outcome = (
                store.window_hit("ip", "subject", DAY, 30),
                store.train_record(key_id, "default", ("low-a", "low-b"), True, PASSED, **(LIMITS | {"daily_cap": 25})),
                store.debit(key_id, 1_000, f"job-{id(store)}-{index}"),
            )
            with lock:
                for name, counted in zip(results, outcome, strict=True):
                    results[name].append(counted)

    threads = [threading.Thread(target=work, args=(store,)) for store in stores for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {name: sum(counted) for name, counted in results.items()} == {"window": 30, "train": 25, "debit": 50}
    assert stores[0].balance(key_id) == 0 and stores[1].window_count("ip", "subject", DAY) == 30
    assert stores[1].train_rows("default", 30)[0] == [(key_id, "low-a", "low-b", 25, 25)]


# ---- Postgres only -------------------------------------------------------------------------


def test_the_api_runs_on_postgres_and_keeps_its_state_across_a_restart(
    make_service: MakeService, postgres_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    providers = FakeProviders()
    for index in range(8):
        providers.script(f"q{index}", "right", "right", trusted="right")
    providers.script("split", "x", "y", trusted="x")
    service = make_service(providers, database_url=postgres_url)
    assert service.store.kind == "postgres"
    assert service.client.get("/healthz").json()["database"] == "postgres"

    assert admin_main(["--db", postgres_url, "create-key", "--label", "pg"]) == 0
    raw_key = next(line.split(": ")[1] for line in capsys.readouterr().out.splitlines() if line.startswith("api_key"))
    assert admin_main(["--db", postgres_url, "add-credit", "--key-id", "1", "--usd", "1"]) == 0
    auth = {"Authorization": f"Bearer {raw_key}"}

    for index in range(8):
        body = service.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth).json()
        assert body["status"] == "agreed" and body["charged"] == 20_200
    resolved = service.client.post("/v1/answers", json={"prompt": "split"}, headers=auth).json()
    assert resolved["status"] == "resolved" and resolved["answer"] == "x"
    assert service.client.post("/v1/try", json={"prompt": "q0"}).status_code == 200
    created = service.client.post("/v1/evaluations", json=[{"prompt": "q1", "expected": "right"}], headers=auth)
    assert service.client.get(created.json()["status_url"], headers=auth).json()["summary"]["evaluated"] == 1
    account = service.client.get("/v1/account", headers=auth).json()
    assert account["usage"]["by_status"] == {"agreed": 9, "resolved": 1, "no_answer": 0}
    trained = service.store.train_rows("default", 30)
    assert trained[0] == [(1, "low-a", "low-b", 9, 8)]  # nine answers; not the trial, not the evaluation

    restarted = make_service(FakeProviders(), database_url=postgres_url)  # a new process, the same database
    assert restarted.store.train_rows("default", 30) == trained
    assert restarted.client.get("/v1/account", headers=auth).json()["balance"] == account["balance"]
    receipt = restarted.client.get(f"/v1/receipts/{resolved['receipt_id']}", headers=auth)
    assert receipt.status_code == 200 and receipt.json()["status"] == "resolved"


def test_postgres_reconnects_after_the_server_drops_the_connection(postgres_url: str) -> None:
    import psycopg

    store = Store(postgres_url)
    key_id, _ = store.create_key("k")
    with psycopg.connect(postgres_url, autocommit=True) as admin:  # kill every other session on this database
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
    assert store.credit(key_id, 7, "after the drop") == 7 and store.ping()


# ---- no server needed ----------------------------------------------------------------------


class FakeConnection:
    """Records what `PostgresDatabase` sends; can be told to fail."""

    def __init__(self, log: list[str], fail_on: str = "") -> None:
        self.log, self.fail_on, self.closed, self.dead = log, fail_on, False, False

    def execute(self, sql: str, params: Any = None) -> FakeConnection:
        if self.dead or (self.fail_on and sql.startswith(self.fail_on)):
            self.fail_on = ""
            raise RuntimeError("connection lost")
        self.log.append(sql if not params else f"{sql} {tuple(params)}")
        return self

    def close(self) -> None:
        self.closed = True


def test_postgres_transactions_lock_commit_roll_back_and_reconnect() -> None:
    log: list[str] = []
    made: list[FakeConnection] = []

    def connect() -> FakeConnection:
        made.append(FakeConnection(log))
        return made[-1]

    database = PostgresDatabase("postgresql://unused", connect=connect)
    with database.begin(True) as con:
        con.execute("UPDATE keys SET label = ? WHERE reference LIKE 'baseline:%' AND id = ?", ("x", 1))
    lock = f"SELECT pg_advisory_xact_lock(%s) ({ADVISORY_LOCK_ID},)"
    assert log == [
        "BEGIN",
        lock,
        "UPDATE keys SET label = %s WHERE reference LIKE 'baseline:%%' AND id = %s ('x', 1)",
        "COMMIT",
    ]
    log.clear()
    with database.begin(False) as con:  # reads: one snapshot, no lock, same connection
        con.execute("SELECT 1")
    assert log == ["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY", "SELECT 1", "COMMIT"] and len(made) == 1
    log.clear()
    with pytest.raises(ValueError), database.begin(True):
        raise ValueError("the caller failed")
    assert log == ["BEGIN", lock, "ROLLBACK"]

    made[0].fail_on = "BEGIN"  # the server dropped the kept connection: one reconnect, then carry on
    log.clear()
    with database.begin(True) as con:
        con.execute("SELECT 2")
    assert len(made) == 2 and made[0].closed and log == ["BEGIN", lock, "SELECT 2", "COMMIT"]
    # It dies mid-transaction: the error reaches the caller, and the connection is not reused.
    with pytest.raises(RuntimeError), database.begin(True) as con:
        made[1].dead = True
        con.execute("SELECT 3")
    with database.begin(False):
        pass
    assert len(made) == 3
    database.close()
    assert made[2].closed


def test_database_targets_and_settings(tmp_path: Path) -> None:
    assert to_postgres("SELECT ? WHERE a LIKE 'b%' AND c = ?") == "SELECT %s WHERE a LIKE 'b%%' AND c = %s"
    assert database_kind("postgres://u:p@h/d") == database_kind("postgresql://h/d") == "postgres"
    assert database_kind("some/file.sqlite3") == database_kind("sqlite:///x") == "sqlite"
    by_url = open_database(f"sqlite:///{tmp_path / 'url.sqlite3'}")
    assert isinstance(by_url, SqliteDatabase) and by_url.path == str(tmp_path / "url.sqlite3")
    assert isinstance(open_database(str(tmp_path / "plain.sqlite3")), SqliteDatabase)
    for bad in ("mysql://h/d", "sqlite:///", ""):
        with pytest.raises(DatabaseError):
            open_database(bad)

    assert Settings.from_env({}).database == "vw_service.sqlite3"
    assert Settings.from_env({"VW_DB_PATH": "/data/x.sqlite3"}).database == "/data/x.sqlite3"
    platform = Settings.from_env({"DATABASE_URL": "postgres://user:secret@db.internal:5432/app", "VW_DB_PATH": "x"})
    assert platform.database == "postgres://user:secret@db.internal:5432/app"
    both = {"DATABASE_URL": "postgres://a/b", "VW_DATABASE_URL": f"sqlite:///{tmp_path / 'own.sqlite3'}"}
    assert Settings.from_env(both).database.startswith("sqlite:///")  # the service's own variable wins
    assert "secret" not in repr(platform)  # the URL holds a password; it is kept out of reprs and logs
    with pytest.raises(ConfigError, match="postgres://"):
        Settings.from_env({"DATABASE_URL": "mysql://h/d"})


def test_healthz_reports_a_lost_database(make_service: MakeService, monkeypatch: pytest.MonkeyPatch) -> None:
    service = make_service()
    healthy = service.client.get("/healthz")
    assert healthy.status_code == 200 and healthy.json()["status"] == "ok" and healthy.json()["database"] == "sqlite"
    monkeypatch.setattr(service.store, "ping", lambda: False)
    lost = service.client.get("/healthz")
    assert lost.status_code == 503 and lost.json()["status"] == "database_unreachable"


def test_market_columns_are_migrated_on_postgres_too(postgres_url: str) -> None:
    """A failed probe must not spoil the transaction that then adds the column."""
    import psycopg
    from test_market_store import ADDRESS, OLD_SCHEMA

    from vw_service.market_store import MIGRATIONS, MarketStore
    from vw_service.token_vault import TokenCipher

    with psycopg.connect(postgres_url, autocommit=True) as con:
        for statement in OLD_SCHEMA.split(";"):
            if statement.strip():
                con.execute(statement)
    database = open_database(postgres_url)
    store = MarketStore(database, token_cipher=TokenCipher(bytes(32)))
    assert store.migrated == [f"{table}.{column}" for table, column, _ in MIGRATIONS]
    (row,) = store.providers()
    assert row.address == ADDRESS and row.access_token == ""
    assert [job.job_key for job in store.due()] == ["0x01"]
    assert MarketStore(database).migrated == []


def test_mpp_payments_replay_sends_and_benchmark_tokens_on_both_engines(open_any: StoreFactory) -> None:
    """The tables added with MPP payment and with sending, and the benchmark column added after its first
    release, behave the same on SQLite and on Postgres."""
    import asyncio

    from vw_service import benchmarks
    from vw_service.mpp_gateway import PaymentLedger, ReplayStore
    from vw_service.sender import SendLedger, fee_micro

    clock = Clock()
    database = open_any().database
    # A benchmarks table from before `access_hash` gets the column at start, once.
    with database.begin(True) as con:
        con.execute(benchmarks.SCHEMA.replace(",\n    access_hash TEXT", ""))
    bench_store = benchmarks.BenchmarkStore(database, lambda: int(clock()), None, 30)
    benchmarks.BenchmarkStore(database, lambda: int(clock()), None, 30)  # a second start adds nothing and does not fail
    token, token_hash = benchmarks.new_access_token()
    bench_id = bench_store.create(benchmarks.NO_KEY, 3, 1, paid=True, access_hash=token_hash)
    assert bench_id is not None
    row = bench_store.get(bench_id)
    assert row is not None and row.opened_by(token) and not row.opened_by(benchmarks.new_access_token()[0])

    # Payments: one transfer buys one thing, also for a second object on the same database.
    ledger, other = PaymentLedger(database, lambda: int(clock())), PaymentLedger(open_any().database, lambda: int(clock()))
    claim = {"challenge_id": "c1", "product": "answer", "payer": "0x" + "aa" * 20, "amount": 4_000, "currency": "0x" + "20" * 20, "chain_id": 4217}
    first = ledger.claim(reference="0x" + "11" * 32, **claim)
    assert first is not None and other.claim(reference="0x" + "11" * 32, **claim) is None
    assert ledger.deliver(first.payment_id, "rcpt_1").status == "delivered"
    second = ledger.claim(reference="0x" + "22" * 32, **claim)
    assert second is not None
    owed = ledger.owe_refund(second.payment_id, "no answer", "rcpt_2")
    assert (owed.status, owed.refund_amount) == ("refund_owed", 4_000)
    assert [r.payment_id for r in other.listing(refunds_only=True)] == [second.payment_id]
    assert other.mark_refunded(second.payment_id, "0x" + "33" * 32) and not other.mark_refunded(second.payment_id, "0x" + "44" * 32)
    found = ledger.by_reference("0x" + "22" * 32)
    assert found is not None and found.status == "refunded" and ledger.by_receipt("rcpt_1") is not None
    clock.time += 1_000
    assert ledger.reconcile() == 0 and isinstance(ledger.totals(), dict)

    async def replay() -> None:
        store = ReplayStore(database, clock)
        assert await store.put_if_absent("k", {"a": 1}) and not await store.put_if_absent("k", {"a": 2})
        assert await store.get("k") == {"a": 1}
        assert await store.put_if_absent_until("short", 1, clock() + 5)
        clock.time += 6
        assert await store.get("short") is None and await store.put_if_absent("short", 2)
        await store.delete("k")
        assert await store.get("k") is None

    asyncio.run(replay())

    # Sends: the lease, the record of a transaction, its replacement, the spend, the failure count, the halt.
    sends = SendLedger(database, clock)
    assert sends.lease("one") and not SendLedger(open_any().database, clock).lease("two") and sends.lease("one")
    sent = sends.record(7, 0, "0x" + "55" * 32, 300_000, 20 * 10**9, 10**9)
    assert sends.spent_today() == fee_micro(300_000, 20 * 10**9) and [r.id for r in sends.pending()] == [sent.id]
    bumped = sends.replaced(sent, "0x" + "66" * 32, 25 * 10**9, 2 * 10**9)
    assert bumped.hashes == ("0x" + "55" * 32, "0x" + "66" * 32) and bumped.max_fee == 25 * 10**9
    sends.finish(bumped, "confirmed", 1_234, note="done")
    assert sends.spent_today() == 1_234 and sends.pending() == [] and sends.recent()[0].status == "confirmed"
    assert sends.failed(7, "reverted") == 1 and sends.failed(7, "reverted") == 2 and sends.attempts(7) == 2
    assert sends.failures()[7]["attempts"] == 2
    sends.retry(7)
    assert sends.attempts(7) == 0 and sends.halted() is None
    sends.halt("daily gas cap reached")
    assert sends.halted() == "daily gas cap reached"
    sends.release("one")
    clock.time += 86_400
    assert sends.halted() is None and sends.spent_today() == 0 and SendLedger(open_any().database, clock).lease("two")


def test_two_copies_share_one_database_on_both_engines(open_any: StoreFactory) -> None:
    """What a deployment without downtime relies on: heartbeats, leases, whose work is orphaned, fair refunds."""
    from vw_service.benchmarks import BenchmarkStore
    from vw_service.instances import DEAD_SECONDS, Instances
    from vw_service.mpp_gateway import EMPTY_REQUEST, PaymentLedger
    from vw_service.shadow import ShadowStore

    clock = Clock()
    stores = [open_any(clock), open_any(clock)]
    old, new = (Instances(store.database, store.now) for store in stores)
    assert old.lease("flush", 30) and not new.lease("flush", 30)
    old.release("flush")
    assert new.lease("flush", 30)

    runs = [BenchmarkStore(s.database, s.now, None, 7, instances=i) for s, i in zip(stores, (old, new), strict=True)]
    first, second = runs[0].create(1, 5, 9), runs[1].create(1, 5, 9)
    assert first and second and runs[0].may_start(first) and not runs[1].may_start(second)
    assert runs[1].fail_interrupted() == 0
    ShadowStore(stores[1], None, 7, instances=new).fail_interrupted()
    clock.time += DEAD_SECONDS + 1  # the old copy is gone, the new one goes on
    new.beat()
    assert runs[1].fail_interrupted() == 1 and runs[1].may_start(second)
    row = runs[1].get(first)
    assert row is not None and row.status == "failed"

    ledger = PaymentLedger(stores[0].database, stores[0].now)
    claim = {"challenge_id": "c", "product": "answer", "amount": 4_000, "currency": "0x" + "20" * 20, "chain_id": 4217}

    def owed(tag: int, payer: str, reason: str) -> str:
        paid = ledger.claim(reference="0x" + f"{tag:064x}", payer=payer, **claim)
        assert paid is not None
        ledger.owe_refund(paid.payment_id, reason)
        return str(paid.payment_id)

    empty, real, other = owed(1, "0xaa", EMPTY_REQUEST), owed(2, "0xaa", "no answer"), owed(3, "0xbb", "no answer")
    assert [r.payment_id for r in ledger.refunds_due()][-1] == empty
    assert ledger.refund_signed(real, net=3_000, gas=1_000, nonce=1, raw="0x", tx_hash="0x01")
    assert [r.payment_id for r in ledger.refunds_due(since=0, payer_cap=3_000)] == [other]
    assert ledger.refunded_since(0, payer="0xaa") == 3_000 and ledger.refunded_since(0, EMPTY_REQUEST, "0xaa") == 0
