"""Answers that take longer than a request may: `POST /v1/answers` and `POST /v1/try` with a deadline.

A proxy in front of the service cuts every request off after a fixed time (AWS API Gateway: 30 seconds,
not adjustable), and an escalated job can take longer: two low-cost providers, then the mid and the trusted
provider, each call allowed up to the provider timeout, and an MPP purchase upstream waits for its payment
transaction. So the job runs in a worker of its own, and the request waits for it at most
`VW_ANSWER_WAIT_SECONDS`. A job that finishes by then is answered exactly as before. One that does not is
answered `202` with its id and `poll_url`, and keeps running; `GET /v1/answers/{id}` then returns `202` while
it runs and, once it is done, the status and body the request would have returned.

Billing per job: the price is held before the job starts (billing.py) and the hold's reference is stored with
the job. The job's result and the decision on the hold (kept as the price when the job completed with an
answer, given back otherwise) are written in one transaction, and only while the job is still `running`, so a
job is charged at most once however often it is polled, and never charged when its result could not be kept.

Restarts: every process marks the jobs it runs with its own id and renews a heartbeat on them. A job whose
heartbeat stopped (its process died: a restart, a crash, a deployment that did not wait) is marked failed by
whichever process looks next, and its hold is given back in the same transaction, the trial part as trial
credit. Two processes sharing one database therefore never take each other's running jobs.

An MPP-paid job carries its `payment_id`. The same timer that sweeps dead jobs runs the hooks given to
`every_sweep` right after the sweep, among them the MPP ledger's `reconcile`, so that a payment whose job lost
its process becomes a refund owed within a few minutes, not at the next start.

Results are kept for `KEEP_SECONDS` after the job finished. Log lines carry ids only.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from .billing import Billing, Hold
from .checked import CheckedRun
from .db import add_missing_columns, has_table
from .errors import ApiError, error_body
from .logs import log
from .store import DAY, Store

logger = logging.getLogger("vw_service")

WORKERS = 32  # jobs run at once in one process; more wait for a worker (and are answered 202 if that takes too long)
BEAT_SECONDS = 30  # how often a process renews the heartbeat of the jobs it runs
STALE_SECONDS = 4 * BEAT_SECONDS  # a running job whose heartbeat is older than this lost its process
KEEP_SECONDS = DAY  # a finished job's result can be polled this long
POLL_SECONDS = 2  # the Retry-After of a pending answer

SCHEMA = """
CREATE TABLE IF NOT EXISTS answer_jobs (
    id TEXT PRIMARY KEY,
    key_id BIGINT,
    route TEXT NOT NULL,
    status TEXT NOT NULL,
    owner TEXT NOT NULL,
    beat_at BIGINT NOT NULL,
    hold_reference TEXT,
    hold_micro BIGINT NOT NULL DEFAULT 0,
    payment_id TEXT,
    status_code BIGINT,
    body TEXT,
    headers TEXT,
    created_at BIGINT NOT NULL,
    finished_at BIGINT
);
CREATE INDEX IF NOT EXISTS answer_jobs_status ON answer_jobs(status, beat_at)
"""
MIGRATIONS = (("answer_jobs", "payment_id", "TEXT"),)  # the MPP payment that bought the job, when one did
INTERRUPTED = error_body(
    "job_interrupted",
    "the job stopped before it finished because the service was restarted; nothing was charged for it on this "
    "service and any credit held for it was given back. Send the request again",
)


@dataclass
class Outcome:
    """What a job's request returns. `run`: a job billed per job, whose hold is kept when it completed."""

    status_code: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    run: CheckedRun | None = None


def outcome_of(response: Response) -> Outcome:
    """An Outcome from a JSON response a route built (with headers, such as an MPP `Payment-Receipt`)."""
    headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-type")}
    body: dict[str, Any] = json.loads(bytes(response.body))
    return Outcome(response.status_code, body, headers)


@dataclass(frozen=True)
class AnswerJobRow:
    id: str
    key_id: int | None
    status: str  # running | done | failed
    status_code: int | None
    body: dict[str, Any] | None
    headers: dict[str, str]


class AnswerJobs:
    def __init__(
        self, store: Store, billing: Billing, wait_seconds: float, *, workers: int = WORKERS, watch: bool = True
    ) -> None:
        """`watch`: renew heartbeats and look for jobs of dead processes on a timer (off in some tests)."""
        self._store, self._db, self._billing, self._wait = store, store.database, billing, wait_seconds
        self._owner = secrets.token_hex(8)
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="answers")
        self._lock = threading.Lock()
        self._running = 0
        self._stop = threading.Event()
        self._hooks: list[Callable[[], object]] = []
        with self._db.begin(True) as con:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)
        add_missing_columns(self._db, MIGRATIONS)
        self.sweep()
        if watch:
            threading.Thread(target=self._watch, daemon=True, name="answer-jobs").start()

    # ---- running a job ----------------------------------------------------------------------

    def submit(
        self, *, route: str, key_id: int | None, work: Callable[[], Outcome], hold: Hold | None = None,
        request_id: str = "", pending: Callable[[Response], Response] | None = None,
        pending_extra: dict[str, Any] | None = None, payment_id: str | None = None,
    ) -> Response:  # fmt: skip
        """Starts `work` and waits for it up to the deadline. Its exceptions are raised here when it ends in
        time, so the app's handlers shape them as before; either way they are stored as its result. A hold is
        given back if the job cannot even be stored. `pending` wraps the 202 (an MPP receipt header);
        `payment_id` names the MPP payment that bought the job, so that it is reconciled once the job is dead."""
        job_id = "ans_" + secrets.token_urlsafe(16)
        try:
            now = self._store.now()
            with self._db.begin(True) as con:
                con.execute(
                    "INSERT INTO answer_jobs (id, key_id, route, status, owner, beat_at, hold_reference, hold_micro,"
                    " payment_id, created_at) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?)",
                    (
                        job_id, key_id, route, self._owner, now, hold.reference if hold else None,
                        hold.price if hold else 0, payment_id, now,
                    ),
                )  # fmt: skip
        except BaseException:
            if hold is not None:
                self._billing.release(hold)
            raise
        with self._lock:
            self._running += 1
        future: Future[Outcome] = self._pool.submit(self._execute, job_id, work, hold, request_id)
        try:
            outcome = future.result(timeout=self._wait)
        except FutureTimeout:
            log(logger, "answer_pending", job_id=job_id, key_id=key_id, route=route, request_id=request_id)
            response = self.pending(job_id, pending_extra)
            return pending(response) if pending is not None else response
        return JSONResponse(outcome.body, status_code=outcome.status_code, headers=outcome.headers)

    def _execute(self, job_id: str, work: Callable[[], Outcome], hold: Hold | None, request_id: str) -> Outcome:
        try:
            try:
                outcome = work()
            except ApiError as error:
                self._finish(job_id, Outcome(error.status, error.body(), error.headers()), hold)
                raise
            except BaseException as error:
                log(logger, "answer_job_error", job_id=job_id, request_id=request_id, error_type=type(error).__name__)
                failed = error_body("internal_error", "internal error", request_id=request_id)
                self._finish(job_id, Outcome(500, failed), hold)
                raise
            self._finish(job_id, outcome, hold)
            return outcome
        finally:
            with self._lock:
                self._running -= 1

    def _finish(self, job_id: str, outcome: Outcome, hold: Hold | None) -> None:
        """Stores the result and, for a held price, keeps or gives back the hold: one transaction, and only
        while the job is still running (a job a sweep already marked failed had its hold given back then)."""
        run = outcome.run
        kept = hold is not None and run is not None and run.completed
        try:
            with self._db.begin(True) as con:
                claimed = con.execute(
                    "UPDATE answer_jobs SET status = 'done', status_code = ?, body = ?, headers = ?, finished_at = ?"
                    " WHERE id = ? AND status = 'running'",
                    (
                        outcome.status_code, json.dumps(jsonable_encoder(outcome.body)), json.dumps(outcome.headers),
                        self._store.now(), job_id,
                    ),
                ).rowcount  # fmt: skip
                if claimed != 1:
                    log(logger, "answer_job_late", job_id=job_id)
                    kept = False
                elif hold is not None and kept:
                    assert run is not None
                    self._billing.record_in(con, hold, run.receipt_id, run.decided_by, run.cost)
                elif hold is not None:
                    self._billing.release_in(con, hold)
        except Exception as error:  # noqa: BLE001 - the job stays running; the sweep gives its hold back
            log(logger, "answer_job_not_stored", job_id=job_id, error_type=type(error).__name__)
            return
        if kept:
            assert hold is not None and run is not None
            self._billing.recorded(hold, run.receipt_id, run.cost)

    # ---- reading a job ----------------------------------------------------------------------

    def get(self, job_id: str) -> AnswerJobRow | None:
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT id, key_id, status, status_code, body, headers FROM answer_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        return AnswerJobRow(
            str(row[0]), None if row[1] is None else int(row[1]), str(row[2]), None if row[3] is None else int(row[3]),
            None if row[4] is None else json.loads(row[4]), json.loads(row[5]) if row[5] else {},
        )  # fmt: skip

    @staticmethod
    def pending(job_id: str, extra: dict[str, Any] | None = None) -> JSONResponse:
        url = f"/v1/answers/{job_id}"
        body = {"id": job_id, "status": "pending", "poll_url": url, "retry_after": POLL_SECONDS} | (extra or {})
        return JSONResponse(body, status_code=202, headers={"Location": url, "Retry-After": str(POLL_SECONDS)})

    def response(self, row: AnswerJobRow) -> Response:
        """What a poll returns: 202 while the job runs, then the status and body its request would have returned."""
        if row.status == "running" or row.status_code is None or row.body is None:
            return self.pending(row.id)
        return JSONResponse(row.body, status_code=row.status_code, headers=row.headers)

    # ---- heartbeats and the jobs of dead processes ---------------------------------------------

    def beat(self) -> None:
        with self._lock:
            if not self._running:
                return
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE answer_jobs SET beat_at = ? WHERE owner = ? AND status = 'running'", (self._store.now(), self._owner)
            )

    def sweep(self) -> int:
        """Marks failed every running job whose heartbeat stopped, giving its hold back, and removes results
        older than `KEEP_SECONDS`. Returns how many jobs it marked failed."""
        now = self._store.now()
        billed_table = has_table(self._db, "job_costs")
        with self._db.begin(True) as con:
            rows = con.execute(
                "SELECT id, key_id, hold_reference, hold_micro FROM answer_jobs WHERE status = 'running' AND beat_at < ?",
                (now - STALE_SECONDS,),
            ).fetchall()
            for job_id, key_id, reference, price in rows:
                billed = billed_table and reference is not None and con.execute(
                    "SELECT 1 FROM job_costs WHERE hold_reference = ?", (reference,)
                ).fetchone() is not None  # fmt: skip
                if reference is not None and key_id is not None and int(price) > 0 and not billed:
                    self._store.credit_in(con, int(key_id), int(price), f"release:{reference}", source=str(reference))
                con.execute(
                    "UPDATE answer_jobs SET status = 'failed', status_code = 503, body = ?, headers = '{}', finished_at = ?"
                    " WHERE id = ? AND status = 'running'",
                    (json.dumps(INTERRUPTED), now, job_id),
                )
            con.execute("DELETE FROM answer_jobs WHERE status <> 'running' AND finished_at < ?", (now - KEEP_SECONDS,))
        if rows:
            log(logger, "answer_jobs_interrupted", jobs=len(rows))
        return len(rows)

    def every_sweep(self, hook: Callable[[], object]) -> None:
        """Runs `hook` on the timer right after each sweep (the MPP ledger's `reconcile`), so that it sees the
        jobs this sweep just marked failed."""
        self._hooks.append(hook)

    def tick(self) -> None:
        """One pass of the timer: renew heartbeats, sweep, then the hooks. A failing hook does not stop the others."""
        self.beat()
        self.sweep()
        for hook in list(self._hooks):
            try:
                hook()
            except Exception as error:  # noqa: BLE001 - the next pass tries again
                log(logger, "answer_jobs_hook_failed", hook=getattr(hook, "__qualname__", "hook"), error_type=type(error).__name__)

    def _watch(self) -> None:
        while not self._stop.wait(BEAT_SECONDS):
            try:
                self.tick()
            except Exception as error:  # noqa: BLE001 - a lost database must not end the timer
                log(logger, "answer_jobs_watch_failed", error_type=type(error).__name__)

    def close(self) -> None:
        """Stops the timer. Running jobs are left to finish (tests use this to stand for a dead process)."""
        self._stop.set()


__all__ = ["AnswerJobRow", "AnswerJobs", "Outcome", "outcome_of"]
