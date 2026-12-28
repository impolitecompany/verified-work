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
The hold and the job's row are written in one transaction too (`open_in`), so no hold is ever without a row.

Retries: a request with an `Idempotency-Key` is one job per account and key. Sent again it gets the same job: `202`
while that runs, then its stored result, with nothing held or run again. A key sent with another request is refused.
A job that ended in an error was not charged and gives its key up, so the same request may be sent again with it.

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

import hashlib
import json
import logging
import re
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

from . import agent_runs
from .billing import Billing, Hold
from .checked import CheckedRun
from .db import Connection, add_missing_columns, has_table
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
MIGRATIONS = (
    ("answer_jobs", "payment_id", "TEXT"),  # the MPP payment that bought the job, when one did
    ("answer_jobs", "retry_key", "TEXT"),  # hash of the account and its Idempotency-Key, while the key is taken
    ("answer_jobs", "request_hash", "TEXT"),
)
RETRY_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS answer_jobs_retry ON answer_jobs(retry_key)"
RETRY_KEY = re.compile(r"[\x21-\x7e]{1,200}")
AGENT_INTERRUPTED = error_body(
    "run_paused", "the step was interrupted and not charged. Check the run, then send its pause_id to POST /v1/agent-runs/{run_id}/resume"
)
INTERRUPTED = error_body(
    "job_interrupted",
    "the job stopped before it finished because the service was restarted; nothing was charged for it on this "
    "service and any credit held for it was given back. Send the request again",
)


@dataclass(frozen=True)
class Retry:
    """A request that may be sent more than once and must be one job."""

    key: str
    request_hash: str

    @classmethod
    def of(cls, header: str | None, wallet_id: int, body: Any) -> Retry | None:
        if header is None:
            return None
        if not RETRY_KEY.fullmatch(header):
            raise ApiError(400, "bad_idempotency_key", "Idempotency-Key must be 1 to 200 printable characters without spaces")
        request = json.dumps(jsonable_encoder(body), sort_keys=True)
        return cls(hashlib.sha256(f"{wallet_id}:{header}".encode()).hexdigest(), hashlib.sha256(request.encode()).hexdigest())


class Repeated(Exception):
    """Another request with the same key opened its job first."""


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
        self._running: set[str] = set()  # the jobs this process is working on now: only their heartbeats are renewed
        self._stop = threading.Event()
        self._hooks: list[Callable[[], object]] = []
        with self._db.begin(True) as con:
            for statement in (SCHEMA + ";" + agent_runs.SCHEMA).split(";"):
                if statement.strip():
                    con.execute(statement)
        add_missing_columns(self._db, MIGRATIONS)
        with self._db.begin(True) as con:
            con.execute(RETRY_INDEX)
        self.sweep()
        if watch:
            threading.Thread(target=self._watch, daemon=True, name="answer-jobs").start()

    # ---- running a job ----------------------------------------------------------------------

    def once(self, retry: Retry | None, start: Callable[[], Response]) -> Response:
        """`start()`, unless this request was already sent: then the job it started the first time."""
        if retry is None:
            return start()
        try:
            return self._repeat(retry) or start()
        except Repeated:
            seen = self._repeat(retry)
        if seen is None:  # the other one has just ended in an error and gave the key up
            raise ApiError(409, "request_in_progress", "the same request was being handled; send it again", retry_after=1)
        return seen

    def _repeat(self, retry: Retry) -> Response | None:
        with self._db.begin(False) as con:
            row = con.execute("SELECT id, request_hash FROM answer_jobs WHERE retry_key = ?", (retry.key,)).fetchone()
        if row is None:
            return None
        if str(row[1]) != retry.request_hash:
            raise ApiError(422, "idempotency_key_reused", "this Idempotency-Key was already used for a different request")
        job = self.get(str(row[0]))
        if job is None:
            return None
        log(logger, "answer_repeated", job_id=job.id, key_id=job.key_id, status=job.status)
        response = self.response(job)
        response.headers["Idempotency-Replayed"] = "true"
        return response

    @staticmethod
    def check_in(con: Connection, retry: Retry | None) -> None:
        """Raises `Repeated` when the key is taken. Before the debit, so that a repeat is never told that the
        credit the first request holds is missing."""
        if retry is not None and con.execute("SELECT 1 FROM answer_jobs WHERE retry_key = ?", (retry.key,)).fetchone():
            raise Repeated

    def open_in(
        self, con: Connection, *, route: str, key_id: int | None, hold: Hold | None = None, payment_id: str | None = None,
        retry: Retry | None = None,
    ) -> str:  # fmt: skip
        """Writes the job's row, in the transaction that takes its hold. Returns its id, for `submit`."""
        prefix = "ans_agent_" if route == "agent" else "ans_"
        job_id, now = prefix + secrets.token_urlsafe(16), self._store.now()
        con.execute(
            "INSERT INTO answer_jobs (id, key_id, route, status, owner, beat_at, hold_reference, hold_micro,"
            " payment_id, created_at, retry_key, request_hash) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id, key_id, route, self._owner, now, hold.reference if hold else None, hold.price if hold else 0,
                payment_id, now, retry.key if retry else None, retry.request_hash if retry else None,
            ),
        )  # fmt: skip
        return job_id

    def submit(
        self, *, route: str, key_id: int | None, work: Callable[[], Outcome], hold: Hold | None = None,
        request_id: str = "", pending: Callable[[Response], Response] | None = None,
        pending_extra: dict[str, Any] | None = None, payment_id: str | None = None, retry: Retry | None = None,
        job_id: str | None = None,
    ) -> Response:  # fmt: skip
        """Starts `work` and waits for it up to the deadline. Its exceptions are raised here when it ends in
        time, so the app's handlers shape them as before; either way they are stored as its result. A job with a
        hold was opened with it (`open_in`) and is named by `job_id`; any other is opened here. `pending` wraps
        the 202 (an MPP receipt header); `payment_id` names the MPP payment that bought the job, so that it is reconciled once the job is dead."""
        assert hold is None or job_id is not None, "a hold is taken together with its job"
        if job_id is None:
            with self._db.begin(True) as con:
                self.check_in(con, retry)
                job_id = self.open_in(con, route=route, key_id=key_id, payment_id=payment_id, retry=retry)
        with self._lock:
            self._running.add(job_id)
        try:
            future: Future[Outcome] = self._pool.submit(self._execute, job_id, work, hold, request_id)
        except BaseException:  # the pool is shut: the job never started
            with self._lock:
                self._running.discard(job_id)
            self._finish(job_id, Outcome(503, INTERRUPTED), hold)
            raise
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
                self._finish(job_id, Outcome(error.status, error.body(), error.headers()), hold, worked=not error.nothing_started)
                raise
            except BaseException as error:
                log(logger, "answer_job_error", job_id=job_id, request_id=request_id, error_type=type(error).__name__)
                failed = error_body("internal_error", "internal error", request_id=request_id)
                self._finish(job_id, Outcome(500, failed), hold, uncertain=True)
                raise
            self._finish(job_id, outcome, hold)
            return outcome
        finally:
            with self._lock:
                self._running.discard(job_id)

    def _finish(self, job_id: str, outcome: Outcome, hold: Hold | None, *, uncertain: bool = False, worked: bool = False) -> None:
        """Stores the result and, for a held price, keeps or gives back the hold: one transaction, and only
        while the job is still running (a job a sweep already marked failed had its hold given back then).
        `uncertain`: the job died of something unforeseen. `worked`: it ended in an error the service names, but
        after a provider may have been asked to work. Both pause an agent's run, because sending the step again
        would buy that work again; after the second, the step's own request keeps returning its stored error. Any
        other error came before all work: the run stays open and the step may be sent again."""
        run = outcome.run
        agent = job_id.startswith("ans_agent_")
        failed = outcome.status_code >= 400
        if agent and failed and worked:
            log(logger, "agent_step_unresolved", job_id=job_id, status_code=outcome.status_code)
        kept = hold is not None and run is not None and run.completed
        try:
            with self._db.begin(True) as con:
                claimed = con.execute(
                    "UPDATE answer_jobs SET status = 'done', status_code = ?, body = ?, headers = ?, finished_at = ?,"
                    " retry_key = CASE WHEN ? THEN NULL ELSE retry_key END WHERE id = ? AND status = 'running'",
                    (
                        outcome.status_code, json.dumps(jsonable_encoder(outcome.body)), json.dumps(outcome.headers),
                        self._store.now(), failed and not (agent and worked), job_id,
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
                if claimed == 1 and agent:
                    event = run.raw.event if kept and run is not None else None
                    agent_runs.finish_in(
                        con, job_id, paid=kept, uncertain=uncertain or (failed and worked), reopen=failed and not (uncertain or worked),
                        pair=(event.provider_a, event.provider_b) if event else (), task=run.task_class if run else "",
                    )
        except Exception as error:
            log(logger, "answer_job_not_stored", job_id=job_id, error_type=type(error).__name__)
            if agent:
                raise ApiError(503, "run_uncertain", "could not confirm the step. Reconcile before continuing") from error
            return
        if claimed != 1 and agent:
            raise ApiError(503, "run_paused", "the step was interrupted. Reconcile before continuing")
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
        """Only the jobs under way here. One whose result could not be stored is no longer under way: its heartbeat
        stops, and a sweep gives its hold back however busy this process is."""
        with self._lock:
            running = sorted(self._running)
        if not running:
            return
        with self._db.begin(True) as con:
            con.execute(
                f"UPDATE answer_jobs SET beat_at = ? WHERE owner = ? AND status = 'running' AND id IN ({', '.join('?' * len(running))})",
                (self._store.now(), self._owner, *running),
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
                agent = str(job_id).startswith("ans_agent_")
                if agent:
                    agent_runs.finish_in(con, str(job_id), paid=billed, uncertain=True)
                con.execute(
                    "UPDATE answer_jobs SET status = 'failed', status_code = 503, body = ?, headers = '{}', finished_at = ?, retry_key = NULL"
                    " WHERE id = ? AND status = 'running'",
                    (json.dumps(AGENT_INTERRUPTED if agent else INTERRUPTED), now, job_id),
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


__all__ = ["AnswerJobRow", "AnswerJobs", "Outcome", "Retry", "outcome_of"]
