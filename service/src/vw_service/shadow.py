"""Shadow jobs: the checked pipeline run beside the customer's own system, off its critical path.

`POST /v1/shadow` takes a task, the answer the customer's system gave and optionally what that system cost
per call. It answers 202 at once; the job runs in a bounded pool of workers (`VW_SHADOW_WORKERS`) behind a
bounded queue (`VW_SHADOW_QUEUE_MAX`; past it, 429 `shadow_queue_full` and nothing is held). Each job is a
real checked job (in market mode a settled job of the provider market) billed per job at the shadow price:
held at acceptance, kept when the job completes, given back when it ends with no answer or fails.

What is stored: the comparison (agree or differ, which rung decided, the price, the execution cost, the
customer's reported cost, and once labelled whether each side was right), and, sealed with the data key
(`VW_BENCHMARK_DATA_KEY`, as benchmark reports), the task, both answers and the label. Without a data key no
shadow job is accepted. The sealed part is removed `VW_SHADOW_RETENTION_DAYS` after acceptance or at once by
`DELETE`; the numbers stay. Log lines carry ids only.

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import json
import logging
import re
import secrets
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Query
from pydantic import BaseModel, ConfigDict, Field
from vw_client.benchmark import BenchmarkError
from vw_client.benchmark import Task as BenchmarkTask
from vw_client.canonical import canonical

from .billing import Billing, Hold
from .checked import Runner
from .config import ShadowSettings, usd_to_nano
from .db import Connection, add_missing_columns, has_table
from .errors import ApiError
from .instances import ORPHANED, Instances
from .logs import log
from .store import DAY, KeyRow, Store
from .token_vault import TokenCipher

logger = logging.getLogger("vw_service")
OPEN = ("queued", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_jobs (
    id TEXT PRIMARY KEY,
    key_id BIGINT NOT NULL,
    external_id TEXT,
    status TEXT NOT NULL,
    task_class TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    finished_at BIGINT,
    expires_at BIGINT NOT NULL,
    their_cost_nano BIGINT,
    price_micro BIGINT NOT NULL DEFAULT 0,
    cost_nano BIGINT NOT NULL DEFAULT 0,
    agree BIGINT,
    decided_by TEXT,
    receipt_id TEXT,
    settlement_ref TEXT,
    labelled BIGINT NOT NULL DEFAULT 0,
    labelled_at BIGINT,
    ours_correct BIGINT,
    theirs_correct BIGINT,
    sealed TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS shadow_jobs_key ON shadow_jobs(key_id, created_at)
"""
MIGRATIONS = (
    # The billing hold of the job, so a restart that interrupts it can give the hold back.
    ("shadow_jobs", "hold_reference", "TEXT"),
    ("shadow_jobs", "owner", "TEXT"),  # the process it is queued in (instances.py)
)
EXTERNAL_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")


def scorer(scoring: dict[str, Any] | None) -> Callable[[str | None, str | None], bool]:
    """How two answers are compared: with `scoring` (a benchmark task's rule, tolerance and catalog), exactly as a
    benchmark compares an answer with its label, so shadow and benchmark results agree; without it, `same`."""
    if not scoring:
        return same
    task = shadow_task(scoring)

    def compare(answer: str | None, reference: str | None) -> bool:
        ours, theirs = task.canonical(answer), task.canonical(reference)
        return ours is not None and theirs is not None and task.correct(ours, theirs)

    return compare


def shadow_task(scoring: dict[str, Any]) -> BenchmarkTask:
    try:
        return BenchmarkTask(
            name="shadow", instruction="shadow comparison", field="answer", answer_format="", rule=str(scoring["rule"]),
            tolerance=Decimal(str(scoring.get("tolerance") or "0")),
            catalog=tuple((str(item), "") for item in scoring.get("catalog") or ()),
        )  # fmt: skip
    except (BenchmarkError, InvalidOperation, KeyError) as error:
        raise ApiError(422, "bad_scoring", f"scoring is not valid: {error}") from None


def same(a: str | None, b: str | None) -> bool:
    """Two answers agree when their canonical forms are equal and not empty."""
    if a is None or b is None:
        return False
    first, second = canonical(a), canonical(b)
    return bool(first) and first == second


@dataclass(frozen=True)
class ShadowRow:
    id: str
    key_id: int
    external_id: str | None
    status: str
    task_class: str
    created_at: int
    finished_at: int | None
    expires_at: int
    their_cost_nano: int | None
    price_micro: int
    cost_nano: int
    agree: bool | None
    decided_by: str | None
    receipt_id: str | None
    settlement_ref: str | None
    labelled: bool
    ours_correct: bool | None
    theirs_correct: bool | None
    content: dict[str, Any] | None
    error: str | None


_COLUMNS = (
    "id, key_id, external_id, status, task_class, created_at, finished_at, expires_at, their_cost_nano, price_micro,"
    " cost_nano, agree, decided_by, receipt_id, settlement_ref, labelled, ours_correct, theirs_correct, sealed, error"
)


def _flag(value: Any) -> bool | None:
    return None if value is None else bool(value)


class ShadowStore:
    def __init__(self, store: Store, cipher: TokenCipher | None, retention_days: int, fresh: bool = True, instances: Instances | None = None) -> None:
        """`fresh` is for the process that runs shadow jobs; the admin CLI passes False. With `instances`, only
        jobs whose process is gone are taken as interrupted; without, all open ones."""
        self._instances = instances
        self._store, self._db, self._cipher, self._retention = store, store.database, cipher, retention_days
        with self._db.begin(True) as con:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)
        add_missing_columns(self._db, MIGRATIONS)
        if fresh:
            self.fail_interrupted()
        self.purge()

    def fail_interrupted(self) -> None:
        """A job does not survive its process: its task was only in memory until it ran. Each interrupted job is
        marked failed and its hold given back (the trial part as trial credit), unless the job had already
        been billed as completed when the process stopped. A job its owner deleted meanwhile stays deleted.
        `finished_at` decides whether a job is open, here and in `finish`, so that each job ends once."""
        billed_table = has_table(self._db, "job_costs")
        orphaned, cutoff = ("", ()) if self._instances is None else (f" AND {ORPHANED}", (self._instances.cutoff(),))
        with self._db.begin(True) as con:
            rows = con.execute(
                "SELECT id, key_id, price_micro, hold_reference FROM shadow_jobs WHERE finished_at IS NULL"
                + orphaned,
                cutoff,
            ).fetchall()
            ended = 0
            for shadow_id, key_id, price, reference in rows:
                billed = billed_table and reference is not None and con.execute(
                    "SELECT 1 FROM job_costs WHERE hold_reference = ?", (reference,)
                ).fetchone() is not None  # fmt: skip
                claimed = con.execute(
                    "UPDATE shadow_jobs SET status = CASE WHEN status IN ('queued', 'running') THEN 'failed' ELSE status END,"
                    " error = 'interrupted by a restart', finished_at = ?, price_micro = ? WHERE id = ? AND finished_at IS NULL",
                    (self._store.now(), int(price) if billed else 0, shadow_id),
                ).rowcount
                if claimed != 1:
                    continue
                ended += 1
                if reference is not None and int(price) > 0 and not billed:
                    self._store.credit_in(con, int(key_id), int(price), f"release:{reference}", source=str(reference))
        if ended:
            log(logger, "shadow_interrupted", jobs=ended)

    @property
    def can_store(self) -> bool:
        return self._cipher is not None

    def _seal(self, shadow_id: str, content: dict[str, Any]) -> str:
        assert self._cipher is not None
        return self._cipher.seal(json.dumps(content, ensure_ascii=False), f"shadow:{shadow_id}")

    def purge(self) -> int:
        with self._db.begin(True) as con:
            return int(con.execute(
                "UPDATE shadow_jobs SET sealed = NULL, status = CASE WHEN status IN ('queued', 'running') THEN status"
                " ELSE 'expired' END WHERE expires_at <= ? AND sealed IS NOT NULL",
                (self._store.now(),),
            ).rowcount)  # fmt: skip

    def create(
        self, key_id: int, external_id: str | None, task_class: str, their_cost_nano: int | None, price: int,
        content: dict[str, Any], hold_reference: str | None = None,
    ) -> str:  # fmt: skip
        with self._db.begin(True) as con:
            return self.create_in(con, key_id, external_id, task_class, their_cost_nano, price, content, hold_reference)

    def create_in(
        self, con: Connection, key_id: int, external_id: str | None, task_class: str, their_cost_nano: int | None, price: int,
        content: dict[str, Any], hold_reference: str | None = None,
    ) -> str:  # fmt: skip
        """`create` inside the transaction that takes the job's hold."""
        shadow_id = "shd_" + secrets.token_urlsafe(16)
        now = self._store.now()
        con.execute(
            "INSERT INTO shadow_jobs (id, key_id, external_id, status, task_class, created_at, expires_at,"
            " their_cost_nano, price_micro, sealed, hold_reference, owner) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                shadow_id, key_id, external_id, task_class, now, now + self._retention * DAY, their_cost_nano,
                price, self._seal(shadow_id, content), hold_reference,
                None if self._instances is None else self._instances.id,
            ),
        )  # fmt: skip
        return shadow_id

    def external_taken(self, key_ids: list[int], external_id: str) -> bool:
        with self._db.begin(False) as con:
            return self.external_taken_in(con, key_ids, external_id)

    @staticmethod
    def external_taken_in(con: Connection, key_ids: list[int], external_id: str) -> bool:
        marks = ",".join("?" for _ in key_ids)
        return con.execute(
            f"SELECT 1 FROM shadow_jobs WHERE external_id = ? AND key_id IN ({marks})", (external_id, *key_ids)
        ).fetchone() is not None  # fmt: skip

    def running(self, shadow_id: str) -> None:
        with self._db.begin(True) as con:
            con.execute("UPDATE shadow_jobs SET status = 'running' WHERE id = ? AND status = 'queued'", (shadow_id,))

    def finish(
        self, shadow_id: str, *, status: str, agree: bool | None, decided_by: str, receipt_id: str | None,
        settlement_ref: str | None, price: int, cost_nano: int, our_answer: str | None,
        bill: Callable[[Connection], None], error: str | None = None,
    ) -> bool:  # fmt: skip
        """Stores the outcome and, in the same transaction, keeps or gives back the hold (`bill`). A job deleted
        or expired while it ran keeps no content. False, with nothing stored or billed, when a sweep had already
        ended the job: its hold was given back then."""
        row = self.get(shadow_id)
        content = row.content if row is not None else None
        sealed = None
        if content is not None:
            content["our_answer"] = our_answer
            sealed = self._seal(shadow_id, content)
        with self._db.begin(True) as con:
            claimed = con.execute(
                "UPDATE shadow_jobs SET status = CASE WHEN status IN ('queued', 'running') THEN ? ELSE status END,"
                " finished_at = ?, agree = ?, decided_by = ?, receipt_id = ?, settlement_ref = ?, price_micro = ?,"
                " cost_nano = ?, error = ?, sealed = CASE WHEN sealed IS NULL OR expires_at <= ? THEN NULL ELSE ? END"
                " WHERE id = ? AND finished_at IS NULL",
                (
                    status, self._store.now(), None if agree is None else int(agree), decided_by, receipt_id,
                    settlement_ref, price, cost_nano, error, self._store.now(), sealed, shadow_id,
                ),
            ).rowcount  # fmt: skip
            if claimed == 1:
                bill(con)
        if claimed != 1:
            log(logger, "shadow_late", shadow_id=shadow_id)
        return claimed == 1

    def label(self, shadow_id: str, label: str) -> ShadowRow:
        row = self.get(shadow_id)
        assert row is not None
        if row.content is None:
            raise ApiError(409, "content_removed", "this shadow job's content was deleted or has expired; it cannot be labelled")
        if row.status in OPEN:
            raise ApiError(409, "not_finished", "label a shadow job once it is done")
        content = row.content | {"label": label}
        compare = scorer(content.get("scoring"))
        ours = compare(content.get("our_answer"), label) if row.status == "done" else None
        theirs = compare(content.get("their_answer"), label)
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE shadow_jobs SET labelled = 1, labelled_at = ?, ours_correct = ?, theirs_correct = ?, sealed = ?"
                " WHERE id = ?",
                (self._store.now(), None if ours is None else int(ours), int(theirs), self._seal(shadow_id, content), shadow_id),
            )
        found = self.get(shadow_id)
        assert found is not None
        return found

    def delete(self, shadow_id: str) -> None:
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE shadow_jobs SET sealed = NULL, status = CASE WHEN status IN ('queued', 'running') THEN 'deleted'"
                " WHEN status = 'done' THEN 'deleted' ELSE status END WHERE id = ?",
                (shadow_id,),
            )

    def _row(self, row: Any) -> ShadowRow:
        content = None
        if row[18] is not None and int(row[7]) > self._store.now() and self._cipher is not None:
            content = json.loads(self._cipher.open(str(row[18]), f"shadow:{row[0]}"))
        return ShadowRow(
            str(row[0]), int(row[1]), None if row[2] is None else str(row[2]), str(row[3]), str(row[4]), int(row[5]),
            None if row[6] is None else int(row[6]), int(row[7]), None if row[8] is None else int(row[8]), int(row[9]),
            int(row[10]), _flag(row[11]), None if row[12] is None else str(row[12]), None if row[13] is None else str(row[13]),
            None if row[14] is None else str(row[14]), bool(row[15]), _flag(row[16]), _flag(row[17]), content,
            None if row[19] is None else str(row[19]),
        )  # fmt: skip

    def get(self, shadow_id: str) -> ShadowRow | None:
        with self._db.begin(False) as con:
            row = con.execute(f"SELECT {_COLUMNS} FROM shadow_jobs WHERE id = ?", (shadow_id,)).fetchone()
        return None if row is None else self._row(row)

    def find(self, key_ids: list[int], ident: str) -> ShadowRow | None:
        """By the service's id or the customer's own `id`, within one account's keys."""
        self.purge()
        marks = ",".join("?" for _ in key_ids)
        with self._db.begin(False) as con:
            row = con.execute(
                f"SELECT {_COLUMNS} FROM shadow_jobs WHERE (id = ? OR external_id = ?) AND key_id IN ({marks})"
                " ORDER BY created_at DESC LIMIT 1",
                (ident, ident, *key_ids),
            ).fetchone()
        return None if row is None else self._row(row)

    def rows(self, key_ids: list[int], since: int) -> list[ShadowRow]:
        self.purge()
        marks = ",".join("?" for _ in key_ids)
        with self._db.begin(False) as con:
            rows = con.execute(
                f"SELECT {_COLUMNS} FROM shadow_jobs WHERE key_id IN ({marks}) AND created_at >= ? ORDER BY created_at DESC, id",
                (*key_ids, since),
            ).fetchall()
        return [self._row(row) for row in rows]


class ShadowQueue:
    """At most `workers` jobs run at once and at most `queue_max` are accepted and unfinished."""

    def __init__(self, settings: ShadowSettings) -> None:
        self._pool = ThreadPoolExecutor(max_workers=settings.workers, thread_name_prefix="shadow")
        self._limit = settings.queue_max
        self._lock = threading.Lock()
        self.pending = 0

    def reserve(self) -> bool:
        with self._lock:
            if self.pending >= self._limit:
                return False
            self.pending += 1
            return True

    def unreserve(self) -> None:
        with self._lock:
            self.pending -= 1

    def submit(self, work: Callable[[], None]) -> None:
        def run() -> None:
            try:
                work()
            finally:
                self.unreserve()

        self._pool.submit(run)


class ScoringIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rule: Literal["exact", "casefold", "numeric", "catalog"]
    tolerance: str | None = Field(default=None, pattern=r"^[0-9]{1,9}(\.[0-9]{1,12})?$")
    catalog: list[str] | None = Field(default=None, max_length=10_000)


class ShadowIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scoring: ScoringIn | None = Field(
        default=None, description="compare answers by this benchmark rule (as a benchmark does); default: canonical forms"
    )
    task: str = Field(min_length=1)
    their_answer: str = Field(max_length=2000)
    their_cost_usd: str | None = Field(default=None, pattern=r"^[0-9]{1,6}(\.[0-9]{1,12})?$")
    task_class: str | None = Field(default=None, max_length=32)
    id: str | None = Field(default=None, max_length=100, description="your own id for this item, to label it by later")


class LabelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=2000, description="the reviewed correct answer")


class ShadowAcceptedOut(BaseModel):
    id: str
    status: str
    status_url: str
    price: int = Field(description="micro-dollars held now, kept if the job completes")


class ShadowOut(BaseModel):
    id: str
    external_id: str | None
    status: str = Field(description="queued, running, done, failed, deleted or expired")
    task_class: str
    created_at: int
    finished_at: int | None
    expires_at: int
    agree: bool | None = Field(description="our answer equals your system's (by `scoring`, else canonical forms)")
    scoring: dict[str, Any] | None = None
    decided_by: str | None = Field(description="low_cost, mid, trusted or nobody")
    price: int = Field(description="micro-dollars charged; 0 when the job ended with no answer")
    their_cost_usd: float | None
    their_answer: str | None
    our_answer: str | None
    label: str | None
    labelled: bool
    ours_correct: bool | None
    theirs_correct: bool | None
    receipt_id: str | None
    settlement_ref: str | None = Field(description="the settled job's key (market mode)")
    content_stored: bool
    error: str | None


class ShadowListOut(BaseModel):
    shadow_jobs: list[ShadowOut]
    since: int


class ShadowDeletedOut(BaseModel):
    id: str
    status: str


def public(row: ShadowRow) -> dict[str, Any]:
    content = row.content or {}
    return {
        "id": row.id, "external_id": row.external_id, "status": row.status, "task_class": row.task_class,
        "created_at": row.created_at, "finished_at": row.finished_at, "expires_at": row.expires_at,
        "agree": row.agree, "decided_by": row.decided_by, "price": row.price_micro,
        "their_cost_usd": None if row.their_cost_nano is None else row.their_cost_nano / 1e9,
        "their_answer": content.get("their_answer"), "our_answer": content.get("our_answer"),
        "label": content.get("label"), "scoring": content.get("scoring"), "labelled": row.labelled, "ours_correct": row.ours_correct,
        "theirs_correct": row.theirs_correct, "receipt_id": row.receipt_id, "settlement_ref": row.settlement_ref,
        "content_stored": row.content is not None, "error": row.error,
    }  # fmt: skip


def add_shadow_routes(
    app: FastAPI,
    *,
    settings: ShadowSettings,
    store: Store,
    shadows: ShadowStore,
    queue: ShadowQueue,
    runner_for: Callable[[], Runner],
    billing: Billing,
    require_key: Callable[..., KeyRow],
    require_account: Callable[..., KeyRow],
    check_prompt: Callable[[str], None],
    origin_for: Callable[[KeyRow, Hold], str],
) -> None:
    """`POST /v1/shadow` takes an API key only; reading, labelling and deleting results take an API key or a
    session (`require_account`)."""
    Key = Annotated[KeyRow, Depends(require_key)]
    Account = Annotated[KeyRow, Depends(require_account)]
    storage_off = "no shadow job is accepted: the service has no data key to seal its content with"

    def work(
        shadow_id: str, prepared: Any, task: str, their_answer: str, task_class: str, hold: Hold, key: KeyRow,
        scoring: dict[str, Any] | None = None,
    ) -> None:  # fmt: skip
        shadows.running(shadow_id)
        try:
            run = runner_for().run(prepared, task, task_class, key.id, kind="shadow", origin=origin_for(key, hold), pair_cap=hold.price)
        except Exception as error:  # noqa: BLE001 - a background job must always leave a final status
            code = error.code if isinstance(error, ApiError) else type(error).__name__
            shadows.finish(
                shadow_id, status="failed", agree=None, decided_by="nobody", receipt_id=None, settlement_ref=None,
                price=0, cost_nano=0, our_answer=None, error=code, bill=lambda con: billing.release_in(con, hold),
            )  # fmt: skip
            log(logger, "shadow_failed", shadow_id=shadow_id, key_id=key.id, error=code)
            return

        def bill(con: Connection) -> None:
            if run.completed:
                billing.record_in(con, hold, run.receipt_id, run.decided_by, run.cost)
            else:
                billing.release_in(con, hold)

        agree = scorer(scoring)(run.answer, their_answer) if run.completed else False
        stored = shadows.finish(
            shadow_id, status="done", agree=agree, decided_by=run.decided_by, receipt_id=run.receipt_id,
            settlement_ref=run.cost.settlement_ref, price=hold.price if run.completed else 0,
            cost_nano=run.cost.total_nano, our_answer=run.answer, bill=bill,
        )  # fmt: skip
        if not stored:
            return
        if run.completed:
            billing.recorded(hold, run.receipt_id, run.cost)
        log(logger, "shadow_done", shadow_id=shadow_id, key_id=key.id, agree=agree, decided_by=run.decided_by)

    @app.post("/v1/shadow", status_code=202, response_model=ShadowAcceptedOut)
    def create_shadow(body: ShadowIn, key: Key) -> dict[str, Any]:
        """Accepted at once; the checked job runs in the background and is billed when it completes."""
        if not shadows.can_store:
            raise ApiError(503, "shadow_storage_off", storage_off)
        check_prompt(body.task)
        scoring = None if body.scoring is None else body.scoring.model_dump(exclude_none=True)
        if scoring is not None:
            shadow_task(scoring)  # refused here, before anything is held, when the rule is not valid
        if body.id is not None:
            if not EXTERNAL_ID.fullmatch(body.id):
                raise ApiError(422, "bad_id", "id may hold letters, digits and _ . : - only, up to 100 characters")
            if shadows.external_taken(store.account_key_ids(key.id), body.id):
                raise ApiError(409, "duplicate_id", "this account already sent a shadow job with that id")
        prepared, task_class = runner_for().prepare(body.task, body.task_class, key.id)
        their_cost = None if body.their_cost_usd is None else usd_to_nano(body.their_cost_usd)
        if not queue.reserve():
            raise ApiError(
                429, "shadow_queue_full", "too many shadow jobs are waiting; this one was not accepted and nothing was charged",
                retry_after=5,
            )  # fmt: skip
        content = {"task": body.task, "their_answer": body.their_answer} | ({"scoring": scoring} if scoring else {})
        siblings, opened = store.account_key_ids(key.id), []

        def still_new(con: Connection) -> None:  # the same id sent twice at once is one job
            if body.id is not None and shadows.external_taken_in(con, siblings, body.id):
                raise ApiError(409, "duplicate_id", "this account already sent a shadow job with that id")

        def open_job(con: Connection, hold: Hold) -> None:
            opened.append(shadows.create_in(con, key.id, body.id, task_class, their_cost, hold.price, content, hold.reference))

        try:
            hold = billing.hold(key, task_class, "shadow", first=still_new, then=open_job)
        except BaseException:
            queue.unreserve()
            raise
        shadow_id = opened[0]
        queue.submit(lambda: work(shadow_id, prepared, body.task, body.their_answer, task_class, hold, key, scoring))
        log(logger, "shadow_queued", shadow_id=shadow_id, key_id=key.id)
        return {"id": shadow_id, "status": "queued", "status_url": f"/v1/shadow/{shadow_id}", "price": hold.price}

    def owned(ident: str, key: KeyRow) -> ShadowRow:
        row = shadows.find(store.account_key_ids(key.id), ident)
        if row is None:
            raise ApiError(404, "not_found", "no such shadow job")
        return row

    @app.get("/v1/shadow", response_model=ShadowListOut)
    def list_shadow(
        key: Account, days: Annotated[int, Query(ge=1, le=365)] = 30, limit: Annotated[int, Query(ge=1, le=500)] = 100
    ) -> dict[str, Any]:
        """The account's shadow jobs of the last `days` days, newest first."""
        since = store.now() - days * DAY
        return {"shadow_jobs": [public(row) for row in shadows.rows(store.account_key_ids(key.id), since)[:limit]], "since": since}

    @app.get("/v1/shadow/{shadow_id}", response_model=ShadowOut)
    def get_shadow(shadow_id: str, key: Account) -> dict[str, Any]:
        """One shadow job, by the service's id or your own `id`."""
        return public(owned(shadow_id, key))

    @app.post("/v1/shadow/{shadow_id}/label", response_model=ShadowOut)
    def label_shadow(shadow_id: str, body: LabelIn, key: Account) -> dict[str, Any]:
        """Attaches the reviewed correct answer; both sides are scored against it."""
        row = shadows.label(owned(shadow_id, key).id, body.label)
        log(logger, "shadow_labelled", shadow_id=row.id, key_id=key.id)
        return public(row)

    @app.delete("/v1/shadow/{shadow_id}", response_model=ShadowDeletedOut)
    def delete_shadow(shadow_id: str, key: Account) -> dict[str, Any]:
        """Removes the task, the answers and the label now. The counts stay."""
        row = owned(shadow_id, key)
        shadows.delete(row.id)
        log(logger, "shadow_deleted", shadow_id=row.id, key_id=key.id)
        return {"id": row.id, "status": "deleted"}
