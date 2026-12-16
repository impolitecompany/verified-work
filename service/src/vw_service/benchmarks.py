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

import json
import logging
import os
import secrets
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Query
from fastapi.responses import HTMLResponse, PlainTextResponse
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
from .db import Database
from .errors import ApiError
from .logs import log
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
    error TEXT
)
"""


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


class BenchmarkStore:
    def __init__(
        self, database: Database, clock: Callable[[], int], cipher: TokenCipher | None, retention_days: int, fresh: bool = True
    ) -> None:
        """`fresh` is for the process that runs benchmarks: it marks runs a restart interrupted as failed.
        The admin CLI passes False, since a run may be under way in the service."""
        self._db, self._now, self._cipher, self._retention = database, clock, cipher, retention_days
        with self._db.begin(True) as con:
            con.execute(SCHEMA)
            if fresh:
                # A run does not survive a restart: the examples were only in memory.
                con.execute(
                    "UPDATE benchmarks SET status = 'failed', error = 'interrupted by a restart', finished_at = ?"
                    " WHERE status IN ('queued', 'running')",
                    (self._now(),),
                )
        self.purge()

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

    def create(self, key_id: int, examples_total: int, unpaid_limit: int) -> str | None:
        """A new benchmark, or None when the key already has `unpaid_limit` unpaid ones within the retention period."""
        self.purge()
        benchmark_id = "bench_" + secrets.token_urlsafe(16)
        now = self._now()
        with self._db.begin(True) as con:
            unpaid = con.execute(
                "SELECT COUNT(*) FROM benchmarks WHERE key_id = ? AND paid = 0 AND status != 'failed' AND created_at > ?",
                (key_id, now - self._retention * DAY),
            ).fetchone()
            if int(unpaid[0]) >= unpaid_limit:
                return None
            con.execute(
                "INSERT INTO benchmarks (id, key_id, status, examples_total, created_at, expires_at, stored)"
                " VALUES (?, ?, 'queued', ?, ?, ?, ?)",
                (benchmark_id, key_id, examples_total, now, now + self._retention * DAY, self.stored),
            )
        return benchmark_id

    def progress(self, benchmark_id: str, done: int) -> None:
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE benchmarks SET status = 'running', examples_done = ? WHERE id = ? AND status IN ('queued', 'running')",
                (done, benchmark_id),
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
                " stored, report, error FROM benchmarks WHERE id = ?",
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
            None if row[11] is None else str(row[11]),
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

    def stats(self) -> dict[str, Any]:
        """Runs under the origin `benchmark`. Unpaid runs are the operator's cost, not customer traffic."""
        self.purge()
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT paid, COUNT(*), COALESCE(SUM(examples_done), 0), COALESCE(SUM(spent_nano), 0) FROM benchmarks"
                " WHERE status != 'failed' GROUP BY paid"
            ).fetchall()
        by_paid = {bool(row[0]): (int(row[1]), int(row[2]), int(row[3])) for row in rows}
        unpaid, paid = by_paid.get(False, (0, 0, 0)), by_paid.get(True, (0, 0, 0))
        return {
            "origin": ORIGIN,
            "note": "benchmark runs are counted here and in no job count; a run is customer traffic only once it is paid",
            "unpaid": {"runs": unpaid[0], "examples": unpaid[1], "model_spend_usd": usd(unpaid[2])},
            "paid": {"runs": paid[0], "examples": paid[1], "model_spend_usd": usd(paid[2])},
        }


ModelFactory = Callable[[Task, Sequence[Example]], Mapping[str, Model]]


@dataclass
class BenchmarkSetup:
    """What the service runs a benchmark with: the arms and prices (a `vw_client.benchmark` configuration)
    and a way to build the models. Tests pass scripted models here; nothing else makes a model call."""

    config: RunConfig
    models: ModelFactory
    cipher: TokenCipher | None = None


def setup_from_env(settings: BenchmarkSettings, env: Mapping[str, str] | None = None) -> BenchmarkSetup | None:
    """The setup named by `VW_BENCHMARK_CONFIG`, or None when benchmarks are not configured. Only
    OpenAI-compatible models are accepted; their keys are read from the variables the file names."""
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
    current_cost_nano: int | None, key_id: int,
) -> None:  # fmt: skip
    """The background job. Whatever happens it leaves a final status, and it logs no content."""
    try:
        config = setup.config
        runner = RunConfig(
            arms=config.arms, ceiling_nano=ceiling_nano, terms=terms, current_cost_nano=current_cost_nano, models={},
            retries=config.retries, markup_bps=config.markup_bps, min_eligible=config.min_eligible,
        ).runner(task, setup.models(task, examples), lambda done, _total: store.progress(benchmark_id, done))  # fmt: skip
        report = runner.run(examples, excluded, submitted=submitted)
        store.finish(benchmark_id, report, runner.spent_nano)
        log(
            logger, "benchmark_done", benchmark_id=benchmark_id, key_id=key_id, origin=ORIGIN,
            completed=int(report["counts"]["completed"]), partial=bool(report["partial"]), spent_nano=runner.spent_nano,
        )  # fmt: skip
    except Exception as error:  # noqa: BLE001 - a background job must always leave a final status
        store.fail(benchmark_id, type(error).__name__)
        log(logger, "benchmark_failed", benchmark_id=benchmark_id, key_id=key_id, error_type=type(error).__name__)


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
) -> Callable[[], dict[str, Any]]:
    """Registers the benchmark routes (every mode) and returns the function that describes the offer for
    `/v1/info`. `live_terms` gives (fee_bps, flat_fee_units, source) read from the settlement contract; in
    its absence the terms are the ones in the benchmark configuration."""
    store = BenchmarkStore(database, clock, setup.cipher if setup else None, settings.retention_days)
    app.state.benchmarks = store
    storage_off = (
        f"no report could be stored: the service has no data key ({settings.data_key_env} is not set), and a "
        "report is never stored unsealed. No benchmark is accepted until the operator sets it"
    )
    Key = Annotated[KeyRow, Depends(require_key)]
    limit = min(settings.max_examples, MAX_EXAMPLES)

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

    def info() -> dict[str, Any]:
        return {
            "available": setup is not None and store.can_store,
            "unavailable_reason": None if setup is not None and store.can_store else "not configured" if setup is None else storage_off,
            "contract_terms": current_terms(),
            "price_usd": micro_to_usd_str(settings.price_micro),
            "payment": "invoiced by the operator; a run is marked paid by hand",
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

    @app.post("/v1/benchmarks", status_code=202)
    def create_benchmark(body: BenchmarkRequest, background: BackgroundTasks, key: Key) -> dict[str, Any]:
        """Runs up to 100 reviewed examples through the arms, within the budget, and stores the report."""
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
        benchmark_id = store.create(key.id, len(examples), settings.unpaid_per_key)
        if benchmark_id is None:
            raise ApiError(
                402, "benchmark_unpaid",
                "this key already has an unpaid benchmark; it has to be paid before another one is run",
                price_usd=micro_to_usd_str(settings.price_micro),
            )  # fmt: skip
        current_cost = None if body.current_cost_usd_per_call is None else usd_to_nano(body.current_cost_usd_per_call)
        background.add_task(
            run_benchmark, store, setup, contract, benchmark_id, task, examples, excluded, len(rows), ceiling,
            current_cost, key.id,
        )  # fmt: skip
        log(
            logger, "benchmark_queued", benchmark_id=benchmark_id, key_id=key.id, origin=ORIGIN, examples=len(examples),
            excluded=len(excluded),
        )  # fmt: skip
        return {
            "id": benchmark_id, "status": "queued", "examples_total": len(examples), "excluded": len(excluded),
            "budget_usd": usd(ceiling), "price_usd": micro_to_usd_str(settings.price_micro), "paid": False,
            "status_url": f"/v1/benchmarks/{benchmark_id}", "report_stored": store.stored,
            "retention_days": settings.retention_days,
        }  # fmt: skip

    def owned(benchmark_id: str, key: KeyRow) -> BenchmarkRow:
        row = store.get(benchmark_id)
        if row is None or row.key_id != key.id:
            raise ApiError(404, "not_found", "no such benchmark")
        return row

    @app.get("/v1/benchmarks/{benchmark_id}", response_model=None)
    def get_benchmark(
        benchmark_id: str, key: Key, format: Annotated[str, Query(pattern="^(json|markdown|html)$")] = "json"
    ) -> Any:
        """Status, and once done the report: JSON by default, `?format=markdown` or `?format=html` for the pages."""
        row = owned(benchmark_id, key)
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
        }  # fmt: skip

    @app.delete("/v1/benchmarks/{benchmark_id}")
    def delete_benchmark(benchmark_id: str, key: Key) -> dict[str, Any]:
        """Removes the report now. A run in progress is abandoned: its result is not stored."""
        owned(benchmark_id, key)
        store.delete(benchmark_id)
        log(logger, "benchmark_deleted", benchmark_id=benchmark_id, key_id=key.id)
        return {"id": benchmark_id, "status": "deleted"}

    return info
