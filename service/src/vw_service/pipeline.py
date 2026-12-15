"""One job through `vw_client.run_job` on the MemoryBackend the service holds, plus billing and the receipt."""

from __future__ import annotations

import hashlib
import random
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from vw_client import JobState, MemoryBackend, NotEnoughProviders, run_job
from vw_client.canonical import answer_hash, canonical, keccak256, task_class_id
from vw_client.clock import ManualClock
from vw_client.replay import model_address

from .config import Settings, nano_to_usd
from .errors import ApiError
from .providers import ModelAnswer, Providers, SpendCapExceeded, Task, UnknownPrompt
from .store import Store

STATUS = {JobState.PASSED: "agreed", JobState.RESOLVED: "resolved", JobState.REFUNDED: "no_answer"}
TRIAL_BUCKET = "trial"
RECORDED_ONLY = "this demo build only answers the recorded example tasks"


class ItemCalls:
    """The model calls made for one prompt. Each model is asked at most once; failures are remembered."""

    def __init__(self, providers: Providers, task: Task) -> None:
        self.providers = providers
        self.task = task
        self.fatal: SpendCapExceeded | None = None
        self._answers: dict[str, ModelAnswer] = {}

    def get(self, model: str) -> ModelAnswer:
        """Never raises: a failed call is an empty answer carrying whatever the attempt cost."""
        if model not in self._answers:
            before = self.task.spent_nano
            try:
                self._answers[model] = self.providers.answer(model, self.task)
            except SpendCapExceeded as error:
                self.fatal = error
                self._answers[model] = ModelAnswer("", 0)
            except Exception:  # noqa: BLE001 - any provider failure is a missing answer
                self._answers[model] = ModelAnswer("", self.task.spent_nano - before)
        return self._answers[model]

    @property
    def spent_nano(self) -> int:
        return sum(answer.cost_nano for answer in self._answers.values())


class _Adapter:
    """A `vw_client.Provider` for one model within one request."""

    def __init__(self, calls: ItemCalls, model: str) -> None:
        self._calls = calls
        self._model = model

    def solve(self, task_prompt: str) -> str:
        return self._calls.get(self._model).text


@dataclass(frozen=True)
class ProviderLine:
    name: str
    role: str  # low_cost | trusted
    answered: bool
    canonical_answer: str | None
    matched_final: bool
    charged: int  # micro-dollars the caller was charged for this provider
    paid: int  # micro-dollars the provider received


@dataclass(frozen=True)
class JobReport:
    receipt_id: str
    job_id: int
    mode: str
    billed: bool
    evaluation_id: str | None
    task_class: str
    spec_hash: str
    prompt_chars: int
    status: str
    answer: str | None
    answer_hash: str | None
    providers: list[ProviderLine]
    budget: int
    charged: int
    fee: int
    refund: int
    model_cost_nano: int
    trusted_baseline_nano: int | None

    def receipt_body(self) -> dict[str, Any]:
        body = asdict(self)
        body["model_cost_usd"] = nano_to_usd(body.pop("model_cost_nano"))
        baseline = body.pop("trusted_baseline_nano")
        body["baseline"] = {"trusted_model_cost_usd": None if baseline is None else nano_to_usd(baseline)}
        return body


class Pipeline:
    """Holds the MemoryBackend. Everything that touches it runs under `lock` (single process only)."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        providers: Providers | None,
        unavailable_reason: str = "",
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.providers = providers
        self.unavailable_reason = unavailable_reason
        self.lock = threading.RLock()
        self._rng = rng or random.SystemRandom()
        pricing = settings.pricing
        # The clock only moves when run_job waits out a deadline, so a missing answer never sleeps.
        self.backend = MemoryBackend(
            model_address("vw-service:treasury"),
            pricing.fee_bps,
            ManualClock(start=int(time.time())),
            chain_id=0,  # no chain: the backend is the in-memory reference
            evaluator_address=model_address("vw-service:evaluator"),
        )
        self._classes: dict[str, bytes] = {}
        self._addresses: dict[str, bytes] = {}
        if providers is not None:
            self._addresses = {m: model_address(m) for m in (*providers.low_cost_models, providers.trusted_model)}

    @property
    def baseline_model(self) -> str:
        assert self.providers is not None
        configured = self.settings.baseline_low_cost_model
        return configured if configured in self.providers.low_cost_models else self.providers.low_cost_models[0]

    def begin(self, prompt: str) -> ItemCalls:
        """Checks that the prompt can be answered at all, before anything is counted or charged."""
        if self.providers is None:
            raise ApiError(503, "providers_unavailable", self.unavailable_reason or "no model providers configured")
        try:
            return ItemCalls(self.providers, self.providers.prepare(prompt))
        except UnknownPrompt:
            raise ApiError(422, "not_a_recorded_example", RECORDED_ONLY, examples="/v1/examples") from None

    def budget_for(self, max_price: int | None) -> int:
        required = self.settings.pricing.required_budget
        if max_price is None:
            return required
        if max_price < required:
            raise ApiError(
                422,
                "max_price_too_low",
                "max_price must cover both low-cost providers and the trusted provider, fees included",
                max_price=max_price,
                required=required,
            )
        return max_price

    def check_funds(self, key_id: int, budget: int) -> None:
        balance = self.store.balance(key_id)
        if balance < budget:
            raise ApiError(
                402,
                "insufficient_credit",
                "the key's prepaid credit does not cover the maximum price of this job; add credit and retry",
                balance=balance,
                required=budget,
            )

    def _class_id(self, name: str) -> bytes:
        if name not in self._classes:
            if len(self._classes) >= self.settings.max_task_classes:
                raise ApiError(422, "too_many_task_classes", "this deployment has reached its task class limit")
            class_id = task_class_id(f"vw-service:{name}")
            pricing = self.settings.pricing
            assert self.providers is not None
            for model, address in self._addresses.items():
                trusted = model == self.providers.trusted_model
                self.backend.set_price(address, class_id, pricing.trusted_price if trusted else pricing.low_cost_price)
            self._classes[name] = class_id
        return self._classes[name]

    def run(
        self,
        calls: ItemCalls,
        *,
        task_class: str,
        max_price: int | None,
        key_id: int | None,
        evaluation_id: str | None = None,
    ) -> JobReport:
        """Runs the job, debits the key for what the job charged, stores the receipt.

        Raises ApiError 402 before running if the key cannot cover the budget, and 503 (nothing
        charged, no receipt) if the job got no answer because a live spend cap stopped the calls.
        """
        providers = calls.providers
        prompt = calls.task.prompt
        with self.lock:
            budget = self.budget_for(max_price)
            if key_id is not None:
                self.check_funds(key_id, budget)
            class_id = self._class_id(task_class)
            caller = model_address("vw-service:trial" if key_id is None else f"vw-service:key:{key_id}")
            self.backend.mint(caller, budget)  # the backend's token stands in for escrow; SQLite holds real credit
            offered = {address: _Adapter(calls, model) for model, address in self._addresses.items()}
            trusted_address = self._addresses[providers.trusted_model]
            try:
                result = run_job(self.backend, caller, prompt, class_id, budget, offered, trusted_address, self._rng)
            except NotEnoughProviders:
                raise ApiError(500, "no_provider_pair", "no pair of low-cost providers fits the budget") from None
            charged = sum(result.charges.values())
            assert charged + result.refund == budget, "backend conservation broken"
            status = STATUS[result.state]
            if status == "no_answer":
                assert charged == 0
                if calls.fatal is not None:
                    raise ApiError(
                        503,
                        "upstream_budget_exhausted",
                        f"the service's {calls.fatal.scope} model spend cap stopped this job; nothing was charged",
                    )

            names = {address: model for model, address in self._addresses.items()}
            asked = [result.provider_a, result.provider_b] + ([trusted_address] if result.escalated else [])
            lines = []
            for address in asked:
                text = canonical(calls.get(names[address]).text).decode("utf-8")
                lines.append(
                    ProviderLine(
                        name=names[address],
                        role="trusted" if address == trusted_address else "low_cost",
                        answered=bool(text),
                        canonical_answer=text or None,
                        matched_final=bool(text) and answer_hash(text) == result.answer_hash,
                        charged=result.charges.get(address, 0),
                        paid=result.payments.get(address, 0),
                    )
                )
            receipt_id = "rcpt_" + secrets.token_urlsafe(16)
            if key_id is not None and charged > 0 and not self.store.debit(key_id, charged, receipt_id):
                raise ApiError(402, "insufficient_credit", "credit ran out while the job was running", required=charged)
            report = JobReport(
                receipt_id=receipt_id,
                job_id=result.job_id,
                mode=providers.mode,
                billed=key_id is not None,
                evaluation_id=evaluation_id,
                task_class=task_class,
                spec_hash="0x" + keccak256(prompt.encode("utf-8")).hex(),
                prompt_chars=len(prompt),
                status=status,
                answer=result.answer,
                answer_hash=None if result.answer_hash is None else "0x" + result.answer_hash.hex(),
                providers=lines,
                budget=budget,
                charged=charged,
                fee=result.fee,
                refund=result.refund,
                model_cost_nano=sum(calls.get(names[address]).cost_nano for address in asked),
                trusted_baseline_nano=providers.known_cost_nano(providers.trusted_model, calls.task),
            )
            self.store.save_receipt(
                receipt_id, key_id, status, charged if key_id is not None else 0, report.receipt_body()
            )
            return report

    # ---- trial budget ------------------------------------------------------------------

    def trial_budget_left(self) -> bool:
        return self.store.spend_today(TRIAL_BUCKET) < self.settings.trial_daily_spend_cap_nano

    def book_trial_spend(self, calls: ItemCalls) -> None:
        self.store.spend_add(TRIAL_BUCKET, calls.spent_nano)


def prompt_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()
