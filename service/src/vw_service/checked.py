"""One checked job, whichever way the service runs it, with what it cost to run.

`MarketRunner` is the production path: the job goes through the provider market exactly like a custodial
`/v1/answers` request (the service's caller account signs one job authorization, the providers answer and
are paid through the settlement contract, the relayer settles it). Its execution cost is what the job's own
records say: the MPP payments the providers reported for every attempt, the contract's fees (flat fee
included) and the configured gas estimate. `PipelineRunner` is the recorded and live modes' in-process
pipeline, for development and tests; there the fee is the in-memory backend's and the model spend is the
request's own books.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .billing import ExecutionCost
from .errors import ApiError
from .evidence import Checks
from .pipeline import JobReport, Pipeline
from .subset import Subset


@dataclass
class CheckedRun:
    receipt_id: str
    status: str  # agreed | resolved | no_answer
    answer: str | None
    decided_by: str  # low_cost | mid | trusted | nobody
    task_class: str
    cost: ExecutionCost
    origin: str
    raw: Any  # JobReport or MarketResult, for the route that shapes the response

    @property
    def completed(self) -> bool:
        return self.status in ("agreed", "resolved") and self.answer is not None


class Runner(Protocol):
    mode: str

    def prepare(self, prompt: str, task_class: str | None, key_id: int | None) -> tuple[Any, str]:
        """Checks that the prompt can be run, before anything is held or queued. (prepared, task class)."""
        ...

    def run(self, prepared: Any, prompt: str, task_class: str, key_id: int, *, kind: str, origin: str, only: Subset | None = None, pair_cap: int | None = None, checks: Checks | None = None, prior: tuple[bytes, ...] | None = None) -> CheckedRun: ...


class PipelineRunner:
    mode = "pipeline"

    def __init__(self, pipeline: Pipeline, gas_nano: int) -> None:
        self.pipeline, self.gas_nano = pipeline, gas_nano

    def prepare(self, prompt: str, task_class: str | None, key_id: int | None) -> tuple[Any, str]:
        calls = self.pipeline.begin(prompt, key_id)
        return calls, self.pipeline.task_class_for(task_class, calls.task)

    def run(self, prepared: Any, prompt: str, task_class: str, key_id: int, *, kind: str, origin: str, only: Subset | None = None, pair_cap: int | None = None, checks: Checks | None = None, prior: tuple[bytes, ...] | None = None) -> CheckedRun:
        report: JobReport = self.pipeline.run(
            prepared, task_class=task_class, max_price=None, key_id=key_id, train=kind == "answer", meter=True
        )
        decided = {"agreed": "low_cost", "resolved": "trusted"}.get(report.status, "nobody")
        cost = ExecutionCost(report.model_cost_nano, report.fee, self.gas_nano, report.charged)
        return CheckedRun(report.receipt_id, report.status, report.answer, decided, task_class, cost, origin, report)


class MarketRunner:
    mode = "market"

    def __init__(self, runtime: Any, settings: Any, gas_nano: int) -> None:
        self.runtime, self.settings, self.gas_nano = runtime, settings, gas_nano

    def prepare(self, prompt: str, task_class: str | None, key_id: int | None) -> tuple[Any, str]:
        if self.runtime.custodial is None:
            raise ApiError(501, "custodial_path_off", "this service holds no caller account; sign the job yourself")
        allowed = self.settings.task_classes
        if task_class is None:
            return None, allowed[0]
        if task_class not in allowed:
            raise ApiError(400, "unknown_task_class", "that task class is not served", allowed=list(allowed))
        return None, task_class

    def run(self, prepared: Any, prompt: str, task_class: str, key_id: int, *, kind: str, origin: str, only: Subset | None = None, pair_cap: int | None = None, checks: Checks | None = None, prior: tuple[bytes, ...] | None = None) -> CheckedRun:
        relayer = self.runtime.relayer
        if pair_cap is not None:  # what the job brings in also pays for settling it
            pair_cap = max(0, pair_cap - relayer.backend.flat_fee() - -(-self.gas_nano // 1_000))
        with relayer.traced("custodial", origin, task_class) as trace:
            try:
                budget = relayer.worst_case(task_class, only)
                if prior is not None:  # an agent's step
                    relayer.check_backing(self.runtime.custodial.address, budget)
                result = relayer.answer_custodial(
                    self.runtime.custodial, prompt, task_class, budget, key_id=key_id, origin=origin,
                    train=kind == "answer", debit=False, only=only, pair_cap=pair_cap, checks=checks, prior=prior,
                )  # fmt: skip
            except ApiError as error:
                error.nothing_started = not trace.started
                raise
        spent_units = 0
        settlement_ref = None
        for receipt in result.attempts or [result.receipt_id]:
            proofs = relayer.db.proofs(receipt)
            seen: set[tuple[str, str]] = set()
            for payment in proofs["upstream_payments"]:
                if payment["reference"] and (payment["provider"], payment["reference"]) in seen:
                    continue
                seen.add((payment["provider"], payment["reference"]))
                spent_units += payment["amount"]
            if receipt == result.receipt_id and proofs["jobs"]:
                settlement_ref = proofs["jobs"][-1]["job_key"]
        event = result.event
        fee = (event.fee if event is not None else 0) if result.status != "no_answer" else 0
        cost = ExecutionCost(
            model_nano=spent_units * 1000, fee_micro=fee, gas_nano=self.gas_nano if result.status != "no_answer" else 0,
            charged_micro=result.charged, attempts=len(result.attempts) or 1, settlement_ref=settlement_ref,
        )  # fmt: skip
        return CheckedRun(result.receipt_id, result.status, result.answer, result.decided_by, task_class, cost, origin, result)
