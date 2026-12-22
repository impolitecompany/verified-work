"""The fixed-price benchmark as a service: `POST /v1/benchmarks` runs `vw_client.benchmark` for a buyer.

What is kept, and for how long:

- The submitted examples and task are held in memory for the run and are never written anywhere.
- The finished report contains the changed examples (input, label, answers). With a data key configured
  (`VW_BENCHMARK_DATA_KEY`, the same kind of key and the same AES-256-GCM sealing as provider tokens,
  `token_vault.TokenCipher`) the report is stored sealed, bound to the benchmark's id. Without a key the
  service accepts no benchmark (`503 benchmark_storage_off`): a buyer gets the full report or nothing.
- A report is removed `retention_days` after the benchmark was created, and at any time by
  `DELETE /v1/benchmarks/{id}`. The row that remains holds counts only. Expired reports are removed by a
  timer (`watch_in_thread`), when the store is opened and on every create, read, listing and count; and a
  read never returns a report past its expiry, whether or not the removal has run yet.
- Log lines carry the benchmark's id, the key's id and counts; never an input, a label or an answer.

A benchmark is not customer traffic: its runs are counted under the origin `benchmark`, apart from every
job count, and split into unpaid and paid. `paid` is set by the operator (`admin mark-benchmark-paid`).

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from vw_client.benchmark import (
    MAX_EXAMPLES,
    RULES,
    BenchmarkError,
    ContractTerms,
    Example,
    Exclusion,
    Model,
    RunConfig,
    Task,
    build_models,
    prepare,
    usd,
    usd_to_nano,
)
from vw_client.benchmark_report import render_html, render_markdown

from .config import BenchmarkSettings, ConfigError, micro_to_usd_str
from .db import Database, add_missing_columns
from .errors import ApiError
from .instances import ORPHANED, Instances
from .logs import log
from .mpp_gateway import MppGateway, Paid, failed_after_payment
from .store import DAY, KeyRow
from .token_vault import TokenCipher, TokenKeyError, is_sealed

logger = logging.getLogger("vw_service")
ORIGIN = "benchmark"
OPEN = ("queued", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS benchmarks (
    id TEXT PRIMARY KEY,
    key_id BIGINT NOT NULL,
    status TEXT NOT NULL,
    examples_total BIGINT NOT NULL,
    examples_done BIGINT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    finished_at BIGINT,
    expires_at BIGINT NOT NULL,
    paid BIGINT NOT NULL DEFAULT 0,
    paid_at BIGINT,
    spent_nano BIGINT NOT NULL DEFAULT 0,
    stored TEXT NOT NULL,
    report TEXT,
    error TEXT,
    access_hash TEXT
)
"""
OTHER_RUN_POLL_SECONDS = 5
MIGRATIONS = (
    # 1: a free run (price 0), counted against the account's free runs and the daily ceiling of free runs.
    ("benchmarks", "free", "BIGINT NOT NULL DEFAULT 0"),
    # The inference budget of the run, nano-dollars: what a free run counts against the daily ceiling while open.
    ("benchmarks", "ceiling_nano", "BIGINT NOT NULL DEFAULT 0"),
    # When the run actually stopped spending. Until then a free run counts against the daily ceiling at its
    # whole budget, whatever its status says (a run deleted mid-way keeps spending until it notices).
    ("benchmarks", "stopped_at", "BIGINT"),
    # The process running it (instances.py).
    ("benchmarks", "owner", "TEXT"),
    # When it began to use the payment channels: from here to `stopped_at` it may be spending.
    ("benchmarks", "started_at", "BIGINT"),
)


# A free run counts towards the account's free runs unless it failed without spending anything.
COUNTS_AS_RUN = "NOT (status = 'failed' AND stopped_at IS NOT NULL AND spent_nano = 0)"


class BenchmarkCancelled(Exception):
    """The benchmark was deleted while it ran: the run stops at the next example."""
# What a buyer who paid with an MPP credential reads and deletes the benchmark with: a secret for this one
# benchmark, kept only as its SHA-256. It is not an API key: nothing else in the service accepts it.
ACCESS_TOKEN_PREFIX = "vwb_"
NO_KEY = 0  # key_id of a benchmark that belongs to no API key (no key has this id)


def new_access_token() -> tuple[str, str]:
    """(the token, shown once; its hash, stored)."""
    token = ACCESS_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class BenchmarkRow:
    id: str
    key_id: int
    status: str
    examples_total: int
    examples_done: int
    created_at: int
    finished_at: int | None
    expires_at: int
    paid: bool
    stored: str  # "encrypted"
    report: dict[str, Any] | None
    error: str | None
    access_hash: str | None = None

    def opened_by(self, token: str) -> bool:
        """Whether `token` is this benchmark's access token."""
        if self.access_hash is None or not token.startswith(ACCESS_TOKEN_PREFIX):
            return False
        return hmac.compare_digest(self.access_hash, hashlib.sha256(token.encode()).hexdigest())


class BenchmarkStore:
    def __init__(
        self, database: Database, clock: Callable[[], int], cipher: TokenCipher | None, retention_days: int, fresh: bool = True,
        instances: Instances | None = None,
    ) -> None:  # fmt: skip
        """`fresh` is for the process that runs benchmarks: it marks runs a restart interrupted as failed.
        The admin CLI passes False, since a run may be under way in the service. With `instances`, only runs
        whose process is gone are taken as interrupted; without, all open ones."""
        self._instances = instances
        self._db, self._now, self._cipher, self._retention = database, clock, cipher, retention_days
        with self._db.begin(True) as con:
            con.execute(SCHEMA)
            # A table made before access tokens existed gets the column.
            if self._db.kind == "postgres":
                con.execute("ALTER TABLE benchmarks ADD COLUMN IF NOT EXISTS access_hash TEXT")
            elif not any(str(column[1]) == "access_hash" for column in con.execute("PRAGMA table_info(benchmarks)").fetchall()):
                con.execute("ALTER TABLE benchmarks ADD COLUMN access_hash TEXT")
        added = add_missing_columns(self._db, MIGRATIONS)
        with self._db.begin(True) as con:
            if "benchmarks.stopped_at" in added:
                # Rows from before the column: a run that is not open has stopped.
                con.execute(
                    "UPDATE benchmarks SET stopped_at = COALESCE(finished_at, created_at) WHERE status NOT IN ('queued', 'running')"
                )
        if fresh:
            self.fail_interrupted()
        self.purge()

    def fail_interrupted(self) -> int:
        """A run does not survive its process: the examples were only in memory. What it spent after its last
        progress report is unknown, so it counts at the larger of that report and its whole budget."""
        now = self._now()
        orphaned, cutoff = ("", ()) if self._instances is None else (f" AND {ORPHANED}", (self._instances.cutoff(),))
        with self._db.begin(True) as con:
            return int(con.execute(
                "UPDATE benchmarks SET status = CASE WHEN status = 'deleted' THEN 'deleted' ELSE 'failed' END,"
                " error = CASE WHEN status = 'deleted' THEN error ELSE 'interrupted by a restart' END,"
                " finished_at = COALESCE(finished_at, ?), stopped_at = ?,"
                " spent_nano = CASE WHEN ceiling_nano > spent_nano THEN ceiling_nano ELSE spent_nano END"
                f" WHERE stopped_at IS NULL{orphaned}",
                (now, now, *cutoff),
            ).rowcount)  # fmt: skip

    def may_start(self, benchmark_id: str) -> bool:
        """Marks the run as running, unless a run of another live process is under way: both would pay from the
        same payment channels, whose state is a file only one process may write. The status does not decide: a
        run deleted or failed meanwhile spends until it is `stopped`. Raises `BenchmarkCancelled`
        when it was deleted while it waited."""
        with self._db.begin(True) as con:
            if self._instances is not None:
                other = con.execute(
                    "SELECT COUNT(*) FROM benchmarks WHERE started_at IS NOT NULL AND stopped_at IS NULL AND owner <> ?"
                    f" AND NOT {ORPHANED}",
                    (self._instances.id, self._instances.cutoff()),
                ).fetchone()
                if int(other[0]) > 0:
                    return False
            started = con.execute(
                "UPDATE benchmarks SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
                (self._now(), benchmark_id),
            ).rowcount
        if started != 1:
            raise BenchmarkCancelled(benchmark_id)
        return True

    @property
    def _owner(self) -> str | None:
        return None if self._instances is None else self._instances.id

    @property
    def stored(self) -> str:
        return "encrypted"

    @property
    def can_store(self) -> bool:
        return self._cipher is not None

    def watch_in_thread(self, interval: float = 3600.0) -> threading.Event:
        """Removes expired reports every `interval` seconds in a daemon thread, so that retention holds on
        a service nobody is calling. Set the returned event to stop it."""
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(interval):
                try:
                    self.purge()
                except Exception:
                    logger.exception("benchmark retention pass failed; expired reports are not being removed")

        threading.Thread(target=loop, daemon=True, name="benchmark-retention").start()
        return stop

    def create(
        self, key_id: int, examples_total: int, unpaid_limit: int, paid: bool = False, access_hash: str | None = None
    ) -> str | None:
        """A new benchmark, or None when the key already has `unpaid_limit` unpaid ones within the retention
        period. `paid`: the payment was verified before this call (an MPP credential), so no limit applies;
        such a benchmark belongs to no key (`NO_KEY`) and is read with the token whose hash is `access_hash`."""
        self.purge()
        benchmark_id = "bench_" + secrets.token_urlsafe(16)
        now = self._now()
        with self._db.begin(True) as con:
            unpaid = con.execute(
                "SELECT COUNT(*) FROM benchmarks WHERE key_id = ? AND paid = 0 AND status != 'failed' AND created_at > ?",
                (key_id, now - self._retention * DAY),
            ).fetchone()
            if not paid and int(unpaid[0]) >= unpaid_limit:
                return None
            con.execute(
                "INSERT INTO benchmarks (id, key_id, status, examples_total, created_at, expires_at, stored, paid, paid_at,"
                " access_hash, owner) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    benchmark_id, key_id, examples_total, now, now + self._retention * DAY, self.stored, int(paid),
                    now if paid else None, access_hash, self._owner,
                ),
            )
        return benchmark_id

    def create_free(
        self, key_id: int, account_keys: Sequence[int], examples_total: int, ceiling_nano: int, runs_allowed: int,
        daily_cap_nano: int,
    ) -> tuple[str | None, str]:  # fmt: skip
        """A free benchmark, or (None, reason): "runs_used" when the account (all its keys together) has had
        `runs_allowed` runs (a run that failed without spending anything does not count), "daily_cap" when this
        run's whole budget does not fit in what is left today of `daily_cap_nano` for all free runs together. A
        run counts with its whole budget until it has actually stopped (deleting a running benchmark does not
        free its budget until the run notices and stops), then with what it spent; both checks and the insert
        are one transaction."""
        self.purge()
        benchmark_id = "bench_" + secrets.token_urlsafe(16)
        now = self._now()
        marks = ",".join("?" for _ in account_keys)
        with self._db.begin(True) as con:
            used = con.execute(
                f"SELECT COUNT(*) FROM benchmarks WHERE free = 1 AND {COUNTS_AS_RUN} AND key_id IN ({marks})",
                tuple(account_keys),
            ).fetchone()
            if int(used[0]) >= runs_allowed:
                return None, "runs_used"
            today = con.execute(
                "SELECT COALESCE(SUM(CASE WHEN stopped_at IS NULL THEN ceiling_nano ELSE spent_nano END), 0)"
                " FROM benchmarks WHERE free = 1 AND created_at >= ?",
                (now - now % DAY,),
            ).fetchone()
            if int(today[0]) + ceiling_nano > daily_cap_nano:
                return None, "daily_cap"
            con.execute(
                "INSERT INTO benchmarks (id, key_id, status, examples_total, created_at, expires_at, stored, paid, free,"
                " ceiling_nano, owner) VALUES (?, ?, 'queued', ?, ?, ?, ?, 0, 1, ?, ?)",
                (benchmark_id, key_id, examples_total, now, now + self._retention * DAY, self.stored, ceiling_nano, self._owner),
            )
        return benchmark_id, ""

    def free_runs_used(self, account_keys: Sequence[int]) -> int:
        marks = ",".join("?" for _ in account_keys)
        with self._db.begin(False) as con:
            row = con.execute(
                f"SELECT COUNT(*) FROM benchmarks WHERE free = 1 AND {COUNTS_AS_RUN} AND key_id IN ({marks})",
                tuple(account_keys),
            ).fetchone()
        return int(row[0])

    def progress(self, benchmark_id: str, done: int, spent_nano: int = 0) -> None:
        """Records progress and what the run has spent so far. Raises `BenchmarkCancelled` when the benchmark
        was deleted meanwhile, which stops the run."""
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE benchmarks SET status = CASE WHEN status = 'queued' THEN 'running' ELSE status END,"
                " examples_done = CASE WHEN status IN ('queued', 'running') THEN ? ELSE examples_done END,"
                " spent_nano = ? WHERE id = ? AND stopped_at IS NULL",
                (done, spent_nano, benchmark_id),
            )
            row = con.execute("SELECT status FROM benchmarks WHERE id = ?", (benchmark_id,)).fetchone()
        if row is None or str(row[0]) not in ("queued", "running"):
            raise BenchmarkCancelled(benchmark_id)

    def stopped(self, benchmark_id: str, spent_nano: int) -> None:
        """The run has stopped spending: its final spend is recorded whatever its status (done, failed or
        deleted), and from now on it counts at that spend instead of its budget."""
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE benchmarks SET spent_nano = ?, stopped_at = ?, finished_at = COALESCE(finished_at, ?) WHERE id = ?",
                (spent_nano, self._now(), self._now(), benchmark_id),
            )

    def finish(self, benchmark_id: str, report: Mapping[str, Any], spent_nano: int) -> None:
        """Stores the report sealed, or not at all. A benchmark deleted while it ran stays deleted, and one
        that finishes past its expiry is stored without its report."""
        if self._cipher is None:
            raise TokenKeyError("no data key is configured: a benchmark report is never stored unsealed")
        text = self._cipher.seal(json.dumps(report, ensure_ascii=False), benchmark_id)
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE benchmarks SET status = 'done', examples_done = ?, finished_at = ?, spent_nano = ?,"
                " report = CASE WHEN expires_at > ? THEN ? ELSE NULL END"
                " WHERE id = ? AND status IN ('queued', 'running')",
                (int(report["counts"]["completed"]), self._now(), spent_nano, self._now(), text, benchmark_id),
            )

    def fail(self, benchmark_id: str, error: str) -> None:
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE benchmarks SET status = 'failed', error = ?, finished_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                (error, self._now(), benchmark_id),
            )

    def purge(self) -> int:
        """Removes every report past its retention. The counts stay."""
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE benchmarks SET report = NULL, status = 'expired' WHERE expires_at <= ? AND (status = 'done' OR report IS NOT NULL)",
                (self._now(),),
            )
            return int(done.rowcount)

    def delete(self, benchmark_id: str) -> bool:
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE benchmarks SET report = NULL, error = NULL, status = 'deleted', finished_at = COALESCE(finished_at, ?)"
                " WHERE id = ? AND status != 'deleted'",
                (self._now(), benchmark_id),
            )
            return int(done.rowcount) > 0

    def set_paid(self, benchmark_id: str, paid: bool = True) -> bool:
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE benchmarks SET paid = ?, paid_at = ? WHERE id = ?",
                (int(paid), self._now() if paid else None, benchmark_id),
            )
            return int(done.rowcount) > 0

    def get(self, benchmark_id: str) -> BenchmarkRow | None:
        self.purge()
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT id, key_id, status, examples_total, examples_done, created_at, finished_at, expires_at, paid,"
                " stored, report, error, access_hash FROM benchmarks WHERE id = ?",
                (benchmark_id,),
            ).fetchone()
        if row is None:
            return None
        report: dict[str, Any] | None = None
        status = str(row[2])
        # Never served past its expiry, whether or not the purge has got to it.
        expired = int(row[7]) <= self._now()
        if expired and status == "done":
            status = "expired"
        if row[10] is not None and not expired:
            text = str(row[10])
            if is_sealed(text):
                if self._cipher is None:
                    raise TokenKeyError("a stored benchmark report is sealed and no data key is configured")
                text = self._cipher.open(text, str(row[0]))
            report = json.loads(text)
        return BenchmarkRow(
            str(row[0]), int(row[1]), status, int(row[3]), int(row[4]), int(row[5]),
            None if row[6] is None else int(row[6]), int(row[7]), bool(row[8]), str(row[9]), report,
            None if row[11] is None else str(row[11]), None if row[12] is None else str(row[12]),
        )  # fmt: skip

    def raw_report(self, benchmark_id: str) -> str | None:
        """The report column as stored (for tests of what is at rest)."""
        with self._db.begin(False) as con:
            row = con.execute("SELECT report FROM benchmarks WHERE id = ?", (benchmark_id,)).fetchone()
        return None if row is None or row[0] is None else str(row[0])

    def listing(self) -> list[tuple[str, int, str, int, bool, int]]:
        self.purge()
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT id, key_id, status, examples_done, paid, created_at FROM benchmarks ORDER BY created_at, id"
            ).fetchall()
        return [(str(r[0]), int(r[1]), str(r[2]), int(r[3]), bool(r[4]), int(r[5])) for r in rows]

    def for_keys(self, key_ids: Sequence[int], limit: int = 100) -> list[dict[str, Any]]:
        """The benchmarks of these keys, newest first, without their reports."""
        self.purge()
        marks = ",".join("?" for _ in key_ids)
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT id, key_id, status, examples_total, examples_done, created_at, finished_at, expires_at, paid, free,"
                f" report IS NOT NULL FROM benchmarks WHERE key_id IN ({marks}) ORDER BY created_at DESC, id LIMIT ?",
                (*key_ids, limit),
            ).fetchall()
        now = self._now()
        return [
            {
                "id": str(r[0]), "key_id": int(r[1]), "status": "expired" if str(r[2]) == "done" and int(r[7]) <= now else str(r[2]),
                "examples_total": int(r[3]), "examples_done": int(r[4]), "created_at": int(r[5]),
                "finished_at": None if r[6] is None else int(r[6]), "expires_at": int(r[7]), "paid": bool(r[8]),
                "free": bool(r[9]), "report_available": bool(r[10]) and int(r[7]) > now,
                "status_url": f"/v1/benchmarks/{r[0]}",
            }
            for r in rows
        ]  # fmt: skip

    def stats(self) -> dict[str, Any]:
        """Runs under the origin `benchmark`. Unpaid runs are the operator's cost, not customer traffic."""
        self.purge()
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT paid, COUNT(*), COALESCE(SUM(examples_done), 0), COALESCE(SUM(spent_nano), 0) FROM benchmarks"
                " WHERE status != 'failed' GROUP BY paid"
            ).fetchall()
            free = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(spent_nano), 0) FROM benchmarks WHERE status != 'failed' AND free = 1"
            ).fetchone()
        by_paid = {bool(row[0]): (int(row[1]), int(row[2]), int(row[3])) for row in rows}
        unpaid, paid = by_paid.get(False, (0, 0, 0)), by_paid.get(True, (0, 0, 0))
        return {
            "origin": ORIGIN,
            "note": "benchmark runs are counted here and in no job count; a run is customer traffic only once it is paid",
            "unpaid": {"runs": unpaid[0], "examples": unpaid[1], "model_spend_usd": usd(unpaid[2])},
            "paid": {"runs": paid[0], "examples": paid[1], "model_spend_usd": usd(paid[2])},
            "free": {"runs": int(free[0]), "model_spend_usd": usd(int(free[1]))},
        }


ModelFactory = Callable[[Task, Sequence[Example]], Mapping[str, Model]]


@dataclass
class BenchmarkSetup:
    """What the service runs a benchmark with: the arms and prices (a `vw_client.benchmark` configuration)
    and a way to build the models. Tests pass scripted models here; nothing else makes a model call."""

    config: RunConfig
    models: ModelFactory
    cipher: TokenCipher | None = None


def data_cipher_from_env(settings: BenchmarkSettings, env: Mapping[str, str] | None = None) -> TokenCipher | None:
    """The data key (`VW_BENCHMARK_DATA_KEY`), which seals benchmark reports, shadow job content and account
    addresses; None when it is not set."""
    env = os.environ if env is None else env
    raw_key = env.get(settings.data_key_env, "") if settings.data_key_env else ""
    try:
        return TokenCipher.from_text(raw_key) if raw_key else None
    except TokenKeyError as error:
        raise ConfigError(f"{settings.data_key_env}: {error}") from None


def setup_from_env(settings: BenchmarkSettings, env: Mapping[str, str] | None = None) -> BenchmarkSetup | None:
    """The setup named by `VW_BENCHMARK_CONFIG`, or None when benchmarks are not configured. Models are bought
    over MPP (the default kind, configured like a wrapped provider's access) or called at an OpenAI-compatible
    endpoint; keys are read from the variables the file names. Recorded models are refused here."""
    env = os.environ if env is None else env
    raw_key = env.get(settings.data_key_env, "") if settings.data_key_env else ""
    try:
        cipher = TokenCipher.from_text(raw_key) if raw_key else None
    except TokenKeyError as error:
        raise ConfigError(f"{settings.data_key_env}: {error}") from None
    del raw_key
    if not settings.config_path:
        return None
    try:
        config = RunConfig.from_json(json.loads(Path(settings.config_path).read_text(encoding="utf-8")))
        if not config.arms.checked:
            raise BenchmarkError("the service's benchmark configuration needs the checked arm")
        used = {name: config.models[name] for name in config.arms.names() if name in config.models}
        probe = Task(name="probe", instruction="probe", field="probe", answer_format="", rule="exact")
        build_models(used, probe, [], env=env)  # fails now, not at the first request
    except (OSError, ValueError, BenchmarkError) as error:
        raise ConfigError(f"VW_BENCHMARK_CONFIG: {error}") from None

    def models(task: Task, examples: Sequence[Example]) -> Mapping[str, Model]:
        return build_models(used, task, examples, env=env)

    return BenchmarkSetup(config, models, cipher)


class CatalogEntryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=300)


class BenchmarkTaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="benchmark", max_length=120)
    instruction: str = Field(min_length=1, max_length=4000)
    field: str = Field(min_length=1, max_length=200)
    answer_format: str = Field(default="", max_length=500)
    rule: str = Field(description="one of: " + ", ".join(RULES))
    tolerance: str | None = Field(default=None, pattern=r"^[0-9]{1,12}(\.[0-9]{1,12})?$")
    catalog: list[CatalogEntryIn] = Field(default_factory=list, max_length=500)


class BenchmarkExampleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, max_length=120)
    input: str = ""
    label: str = Field(default="", max_length=500)
    current: str | None = Field(default=None, max_length=500)
    severity: str | None = Field(default=None, max_length=20)
    exclude: str | None = Field(default=None, max_length=120)


class BenchmarkSummaryOut(BaseModel):
    id: str
    key_id: int
    status: str = Field(description="queued, running, done, failed, deleted or expired")
    examples_total: int
    examples_done: int
    created_at: int
    finished_at: int | None
    expires_at: int
    paid: bool
    free: bool
    report_available: bool
    status_url: str


class BenchmarkListOut(BaseModel):
    benchmarks: list[BenchmarkSummaryOut]


class BenchmarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: BenchmarkTaskIn
    examples: list[BenchmarkExampleIn]
    budget_usd: str | None = Field(
        default=None, pattern=r"^[0-9]{1,6}(\.[0-9]{1,9})?$",
        description="the inference budget for this run; the run stops cleanly before a call that could exceed it",
    )  # fmt: skip
    current_cost_usd_per_call: str | None = Field(default=None, pattern=r"^[0-9]{1,6}(\.[0-9]{1,9})?$")


def run_benchmark(
    store: BenchmarkStore, setup: BenchmarkSetup, terms: ContractTerms, benchmark_id: str, task: Task,
    examples: Sequence[Example], excluded: Sequence[Exclusion], submitted: int, ceiling_nano: int,
    current_cost_nano: int | None, key_id: int, on_failed: Callable[[str], None] | None = None,
) -> None:  # fmt: skip
    """The background job. Whatever happens it leaves a final status, and it logs no content. `on_failed` is
    told when the run fails (a run paid for with an MPP credential then has a refund owed)."""
    holder: dict[str, Any] = {}

    def spent() -> int:
        runner = holder.get("runner")
        return int(runner.spent_nano) if runner is not None else 0

    try:
        config = setup.config
        while not store.may_start(benchmark_id):
            time.sleep(OTHER_RUN_POLL_SECONDS)
        holder["runner"] = RunConfig(
            arms=config.arms, ceiling_nano=ceiling_nano, terms=terms, current_cost_nano=current_cost_nano, models={},
            retries=config.retries, markup_bps=config.markup_bps, min_eligible=config.min_eligible,
        ).runner(task, setup.models(task, examples), lambda done, _total: store.progress(benchmark_id, done, spent()))  # fmt: skip
        report = holder["runner"].run(examples, excluded, submitted=submitted)
        store.finish(benchmark_id, report, spent())
        log(
            logger, "benchmark_done", benchmark_id=benchmark_id, key_id=key_id, origin=ORIGIN,
            completed=int(report["counts"]["completed"]), partial=bool(report["partial"]), spent_nano=spent(),
        )  # fmt: skip
    except BenchmarkCancelled:
        log(logger, "benchmark_cancelled", benchmark_id=benchmark_id, key_id=key_id, spent_nano=spent())
    except Exception as error:  # noqa: BLE001 - a background job must always leave a final status
        store.fail(benchmark_id, type(error).__name__)
        log(logger, "benchmark_failed", benchmark_id=benchmark_id, key_id=key_id, error_type=type(error).__name__)
        if on_failed is not None:
            on_failed(benchmark_id)
    finally:
        store.stopped(benchmark_id, spent())


def add_benchmark_routes(
    app: FastAPI,
    *,
    settings: BenchmarkSettings,
    database: Database,
    clock: Callable[[], int],
    setup: BenchmarkSetup | None,
    require_key: Callable[..., KeyRow],
    max_input_chars: int,
    live_terms: Callable[[], tuple[int, int, str]] | None = None,
    optional_key: Callable[..., KeyRow | None] | None = None,
    gateway: MppGateway | None = None,
    require_reader: Callable[..., KeyRow | str] | None = None,
    paid_operations: dict[str, Callable[[], dict[str, Any] | None]] | None = None,
    account_keys: Callable[[int], list[int]] | None = None,
    instances: Instances | None = None,
) -> Callable[[], dict[str, Any]]:
    """Registers the benchmark routes (every mode) and returns the function that describes the offer for
    `/v1/info`. `live_terms` gives (fee_bps, flat_fee_units, source) read from the settlement contract; in
    its absence the terms are the ones in the benchmark configuration."""
    store = BenchmarkStore(database, clock, setup.cipher if setup else None, settings.retention_days, instances=instances)
    app.state.benchmarks = store
    storage_off = (
        f"no report could be stored: the service has no data key ({settings.data_key_env} is not set), and a "
        "report is never stored unsealed. No benchmark is accepted until the operator sets it"
    )
    MaybeKey = Annotated[KeyRow | None, Depends(optional_key or require_key)]
    limit = min(settings.max_examples, MAX_EXAMPLES)
    # A benchmark is bought with an MPP credential when the service takes them and the price is above zero.
    mpp_on = gateway is not None and require_reader is not None and optional_key is not None and settings.price_micro > 0
    # Who may read or delete one benchmark: the API key it belongs to, or the holder of its access token.
    Reader = Annotated[KeyRow | str, Depends(require_reader or require_key)]

    def refund_failed_run(benchmark_id: str) -> None:
        if gateway is not None:
            gateway.ledger.owe_refund_for(benchmark_id, "the benchmark run failed")

    def payment_of(benchmark_id: str) -> dict[str, Any] | None:
        row = gateway.ledger.by_receipt(benchmark_id) if gateway is not None else None
        return None if row is None else row.public()

    def benchmark_payment_info() -> dict[str, Any] | None:
        if not mpp_on or setup is None or not store.can_store:
            return None
        assert gateway is not None
        return {
            "offers": [
                gateway.offer(
                    settings.price_micro,
                    f"One benchmark of up to {limit} labelled examples: scorecard, changed answers and a decision "
                    "summary. Fixed price.",
                )
            ],
            "network": f"eip155:{gateway.settings.chain_id}", "recipient": gateway.settings.recipient, "unitType": "benchmark",
            **gateway.listing(settings.price_micro, settings.price_micro),
        }  # fmt: skip

    if paid_operations is not None:
        paid_operations["/v1/benchmarks"] = benchmark_payment_info

    def terms() -> ContractTerms:
        assert setup is not None
        configured = setup.config.terms
        if live_terms is None:
            if configured is None:
                raise ApiError(501, "benchmarks_off", "the benchmark configuration has no contract terms")
            return configured
        fee_bps, flat_fee, source = live_terms()
        return ContractTerms(
            fee_bps, flat_fee, configured.token_decimals if configured else 6, configured.gas_per_job if configured else None,
            configured.base_fee_wei if configured else None, source,
        )  # fmt: skip

    def current_terms() -> dict[str, Any] | None:
        """The fee terms a benchmark queued now would use; in market mode read from the contract."""
        try:
            if setup is not None:
                return terms().to_json()
            if live_terms is not None:
                fee_bps, flat_fee, source = live_terms()
                return ContractTerms(fee_bps, flat_fee, source=source).to_json()
        except Exception:  # noqa: BLE001 - the description of the offer must not fail with the chain
            return None
        return None

    def keys_of(key_id: int) -> list[int]:
        return account_keys(key_id) if account_keys is not None else [key_id]

    def info() -> dict[str, Any]:
        free_terms = (
            {
                "runs_per_account": settings.free_runs_per_account,
                "daily_ceiling_usd": usd(settings.free_daily_spend_nano),
                "when_the_ceiling_is_reached": "new free runs are refused with 429 free_benchmark_capacity until the "
                "next UTC day; runs already accepted finish",
            }
            if settings.free
            else None
        )
        return {
            "free": free_terms,
            "available": setup is not None and store.can_store,
            "unavailable_reason": None if setup is not None and store.can_store else "not configured" if setup is None else storage_off,
            "contract_terms": current_terms(),
            "price_usd": micro_to_usd_str(settings.price_micro),
            "payment": "free: no payment" if settings.free else (
                "an MPP credential (POST without an API key answers 402 with the challenge), or an API key and an "
                "invoice from the operator, who then marks the run paid by hand"
                if mpp_on
                else "invoiced by the operator; a run is marked paid by hand"
            ),
            "mpp": mpp_on,
            "max_examples": limit,
            "max_budget_usd": usd(settings.max_budget_nano),
            "max_input_chars": max_input_chars,
            "rules": list(RULES),
            "retention": {
                "days": settings.retention_days,
                "report": "encrypted at rest; never stored unsealed",
                "submitted_examples": "held in memory for the run, never stored",
                "delete": "DELETE /v1/benchmarks/{id}",
            },
            "stats": store.stats(),
        }

    @app.post("/v1/benchmarks", status_code=202, response_model=None)
    def create_benchmark(request: Request, body: BenchmarkRequest, background: BackgroundTasks, key: MaybeKey) -> Any:
        """Runs up to 100 reviewed examples through the arms, within the budget, and stores the report. With
        an API key the run is invoiced; without one the answer is a 402 with an MPP challenge for the fixed
        price, and the run starts when the request comes back with the credential."""
        if key is None and not mpp_on:
            raise ApiError(401, "missing_api_key", "send the API key as 'Authorization: Bearer <key>'")
        if setup is None:
            raise ApiError(501, "benchmarks_off", "this service is not configured to run benchmarks")
        if not store.can_store:
            raise ApiError(503, "benchmark_storage_off", storage_off)
        if not 1 <= len(body.examples) <= limit:
            raise ApiError(
                422, "bad_example_count", f"send between 1 and {limit} examples", examples=len(body.examples), limit=limit
            )
        for index, example in enumerate(body.examples):
            if len(example.input) > max_input_chars:
                raise ApiError(
                    422, "input_too_long", f"examples[{index}].input is limited to {max_input_chars} characters",
                    limit=max_input_chars,
                )  # fmt: skip
        ceiling = settings.max_budget_nano if body.budget_usd is None else usd_to_nano(body.budget_usd)
        if not 0 < ceiling <= settings.max_budget_nano:
            raise ApiError(
                422, "bad_budget", f"budget_usd must be above zero and at most {usd(settings.max_budget_nano)}",
                max_budget_usd=usd(settings.max_budget_nano),
            )  # fmt: skip
        try:
            task = Task.from_json(body.task.model_dump(exclude_none=True))
        except BenchmarkError as error:
            raise ApiError(422, "bad_task", str(error)) from None
        rows = [example.model_dump(exclude_none=True) for example in body.examples]
        examples, excluded = prepare(rows, task, limit)
        if not examples:
            reasons = sorted({item.reason.split(":")[0] for item in excluded})
            raise ApiError(422, "no_eligible_examples", "every example was excluded", reasons=reasons)
        contract = terms()
        # Everything above is checked before a price is asked, so a request that cannot run is never paid for.
        paid: Paid | None = None
        access_token: str | None = None
        if key is None:
            assert gateway is not None
            outcome = gateway.charge(
                request, product="benchmark", price=lambda: settings.price_micro,
                description=f"One benchmark of up to {limit} examples",
            )  # fmt: skip
            if not isinstance(outcome, Paid):
                return outcome
            paid = outcome
            try:
                key_id = NO_KEY
                access_token, access_hash = new_access_token()
                benchmark_id = store.create(key_id, len(examples), 0, paid=True, access_hash=access_hash)
                assert benchmark_id is not None
            except Exception as error:  # noqa: BLE001 - the payment was taken: say what is owed
                row = gateway.owe_refund(paid, f"the benchmark could not be queued ({type(error).__name__})")
                return failed_after_payment(paid, row, "benchmark_failed_after_payment", "The benchmark could not be queued.")
        elif settings.free:
            key_id = key.id
            benchmark_id, refusal = store.create_free(
                key_id, keys_of(key_id), len(examples), ceiling, settings.free_runs_per_account,
                settings.free_daily_spend_nano,
            )  # fmt: skip
            if refusal == "runs_used":
                raise ApiError(
                    402, "free_benchmarks_used",
                    f"this account has used its {settings.free_runs_per_account} free benchmarks; run the checked "
                    "pipeline on live traffic with POST /v1/shadow instead",
                    runs_allowed=settings.free_runs_per_account,
                )  # fmt: skip
            if refusal == "daily_cap":
                now = clock()
                raise ApiError(
                    429, "free_benchmark_capacity",
                    "today's capacity for free benchmarks is used up; nothing was queued. Send the same request again "
                    "after the next UTC midnight",
                    retry_after=DAY - now % DAY,
                )  # fmt: skip
        else:
            key_id = key.id
            benchmark_id = store.create(key_id, len(examples), settings.unpaid_per_key)
        if benchmark_id is None:
            raise ApiError(
                402, "benchmark_unpaid",
                "this key already has an unpaid benchmark; it has to be paid before another one is run",
                price_usd=micro_to_usd_str(settings.price_micro),
            )  # fmt: skip
        current_cost = None if body.current_cost_usd_per_call is None else usd_to_nano(body.current_cost_usd_per_call)
        background.add_task(
            run_benchmark, store, setup, contract, benchmark_id, task, examples, excluded, len(rows), ceiling,
            current_cost, key_id, refund_failed_run if paid is not None else None,
        )  # fmt: skip
        log(
            logger, "benchmark_queued", benchmark_id=benchmark_id, key_id=key_id, origin=ORIGIN, examples=len(examples),
            excluded=len(excluded), paid=paid is not None,
        )  # fmt: skip
        queued = {
            "id": benchmark_id, "status": "queued", "examples_total": len(examples), "excluded": len(excluded),
            "budget_usd": usd(ceiling), "price_usd": micro_to_usd_str(settings.price_micro), "paid": paid is not None,
            "status_url": f"/v1/benchmarks/{benchmark_id}", "report_stored": store.stored,
            "retention_days": settings.retention_days, "free": settings.free and paid is None,
        }  # fmt: skip
        if settings.free and key is not None:
            queued["free_runs_left"] = max(0, settings.free_runs_per_account - store.free_runs_used(keys_of(key.id)))
        if paid is None:
            return queued
        assert gateway is not None
        row = gateway.deliver(paid, benchmark_id)
        queued |= {
            "access_token": access_token,
            "access": "keep access_token: it is shown once. Send it as 'Authorization: Bearer <access_token>' to GET "
            "status_url (status and report) and to DELETE it. It opens this benchmark and nothing else. If the run "
            "fails, a refund of the payment is recorded as owed.",
            "payment": row.public(),
        }
        return paid.receipt(JSONResponse(queued, status_code=202))

    Account = Annotated[KeyRow, Depends(require_key)]

    @app.get("/v1/benchmarks", response_model=BenchmarkListOut)
    def list_benchmarks(key: Account, limit: Annotated[int, Query(ge=1, le=500)] = 100) -> dict[str, Any]:
        """The account's benchmarks, newest first, without reports (API key or session)."""
        return {"benchmarks": store.for_keys(keys_of(key.id), limit)}

    def owned(benchmark_id: str, reader: KeyRow | str) -> BenchmarkRow:
        row = store.get(benchmark_id)
        if isinstance(reader, str):
            allowed = row is not None and row.opened_by(reader)
        else:
            allowed = row is not None and row.key_id != NO_KEY and row.key_id in keys_of(reader.id)
        if row is None or not allowed:
            raise ApiError(404, "not_found", "no such benchmark")
        return row

    @app.get("/v1/benchmarks/{benchmark_id}", response_model=None)
    def get_benchmark(
        benchmark_id: str, reader: Reader, format: Annotated[str, Query(pattern="^(json|markdown|html)$")] = "json"
    ) -> Any:
        """Status, and once done the report: JSON by default, `?format=markdown` or `?format=html` for the pages."""
        row = owned(benchmark_id, reader)
        if format != "json":
            if row.report is None:
                raise ApiError(404, "no_report", "there is no report for this benchmark (not done, deleted or expired)")
            if format == "html":
                return HTMLResponse(render_html(row.report), headers={"Cache-Control": "no-store"})
            return PlainTextResponse(render_markdown(row.report), media_type="text/markdown", headers={"Cache-Control": "no-store"})
        return {
            "id": row.id, "status": row.status, "examples_total": row.examples_total, "examples_done": row.examples_done,
            "created_at": row.created_at, "finished_at": row.finished_at, "expires_at": row.expires_at, "paid": row.paid,
            "report_stored": row.stored, "error": row.error, "report": row.report,
            "payment": payment_of(row.id),
        }  # fmt: skip

    @app.delete("/v1/benchmarks/{benchmark_id}")
    def delete_benchmark(benchmark_id: str, reader: Reader) -> dict[str, Any]:
        """Removes the report now. A run in progress is cancelled: it stops at the next example and its result
        is not stored."""
        owned(benchmark_id, reader)
        store.delete(benchmark_id)
        log(logger, "benchmark_deleted", benchmark_id=benchmark_id, key_id=NO_KEY if isinstance(reader, str) else reader.id)
        return {"id": benchmark_id, "status": "deleted"}

    return info
