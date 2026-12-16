"""One job through `vw_client.run_job` on the MemoryBackend the service holds, plus billing and the receipt."""

from __future__ import annotations

import hashlib
import random
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from vw_client import JobState, MemoryBackend, NotEnoughProviders, PairingPolicy, ProviderAnswer, run_job
from vw_client.canonical import answer_hash, canonical, keccak256, task_class_id
from vw_client.clock import ManualClock
from vw_client.replay import model_address

from .config import Settings, nano_to_usd
from .errors import ApiError
from .providers import ModelAnswer, Providers, SpendCapExceeded, Task, UnknownPrompt
from .selection_state import shared_state
from .store import Store

STATUS = {JobState.PASSED: "agreed", JobState.RESOLVED: "resolved", JobState.REFUNDED: "no_answer"}
TRIAL_BUCKET = "trial"
RECORDED_ONLY = "this demo build only answers the recorded example tasks"


class ItemCalls:
    """The model calls made for one prompt: each model is asked at most once, results and failures are kept.

    The pipeline job and the single-model baselines of an evaluation share these, so a model that
    both need is paid for once.
    """

    def __init__(self, providers: Providers, task: Task) -> None:
        self.providers = providers
        self.task = task
        self._answers: dict[str, ModelAnswer] = {}
        self._errors: dict[str, Exception] = {}
        self._costs: dict[str, int] = {}

    def call(self, model: str) -> ModelAnswer:
        """The model's answer. A failure is raised, and raised again on every later request for that model."""
        if model in self._errors:
            raise self._errors[model]
        if model not in self._answers:
            before = self.task.spent_nano
            try:
                self._answers[model] = self.providers.answer(model, self.task)
            except Exception as error:
                self._errors[model] = error
                self._costs[model] = self.task.spent_nano - before  # what the failed attempt was booked at
                raise
            self._costs[model] = self._answers[model].cost_nano
        return self._answers[model]

    def text(self, model: str) -> str:
        """The answer text, or "" when the model failed. Never raises."""
        try:
            return self.call(model).text
        except Exception:  # noqa: BLE001 - a failed baseline call is an unanswered baseline
            return ""

    def cost_nano(self, model: str) -> int:
        return self._costs.get(model, 0)

    def cap_hit(self) -> SpendCapExceeded | None:
        return next((e for e in self._errors.values() if isinstance(e, SpendCapExceeded)), None)

    @property
    def spent_nano(self) -> int:
        return sum(self._costs.values())


class _Adapter:
    """A `vw_client.Provider` for one model within one request. Failures propagate; run_job records them."""

    def __init__(self, calls: ItemCalls, model: str) -> None:
        self._calls = calls
        self._model = model

    def solve(self, task_prompt: str) -> ProviderAnswer:
        answer = self._calls.call(self._model)
        return ProviderAnswer(answer.text, answer.cost_nano)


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


def cap_error(error: SpendCapExceeded) -> ApiError:
    if error.scope == "key":
        return ApiError(
            429,
            "key_spend_cap_reached",
            "this API key has reached its daily model spend cap; nothing was charged for this request",
        )
    return ApiError(
        503,
        "upstream_budget_exhausted",
        f"the service's {error.scope} model spend cap stopped this job; nothing was charged",
    )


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
        # Selection statistics are not held here: they are rebuilt per job from the per-key rows in
        # the database (selection_state.py), so they survive restarts and no single caller owns them.
        self.policy = PairingPolicy(settings.pair_explore_bps, settings.pair_min_jobs, settings.pair_prior_weight)
        # The operator's allowlist is the whole registry: callers cannot add task classes.
        self._classes = {name: task_class_id(f"vw-service:{name}") for name in settings.task_classes}
        self._addresses: dict[str, bytes] = {}
        if providers is not None:
            self._addresses = {m: model_address(m) for m in (*providers.low_cost_models, providers.trusted_model)}
            for model, address in self._addresses.items():
                price = pricing.trusted_price if model == providers.trusted_model else pricing.low_cost_price
                for class_id in self._classes.values():
                    self.backend.set_price(address, class_id, price)

    @property
    def baseline_model(self) -> str:
        assert self.providers is not None
        configured = self.settings.baseline_low_cost_model
        return configured if configured in self.providers.low_cost_models else self.providers.low_cost_models[0]

    def begin(self, prompt: str, key_id: int | None = None) -> ItemCalls:
        """Checks that the prompt can be answered at all, before anything is counted or charged."""
        if self.providers is None:
            raise ApiError(503, "providers_unavailable", self.unavailable_reason or "no model providers configured")
        try:
            task = self.providers.prepare(prompt, None if key_id is None else str(key_id))
        except UnknownPrompt:
            raise ApiError(422, "not_a_recorded_example", RECORDED_ONLY, examples="/v1/examples") from None
        return ItemCalls(self.providers, task)

    def task_class_for(self, requested: str | None, task: Task | None = None) -> str:
        """The class a job runs in: the requested one if the operator allows it, else the provider set's
        suggestion for the prompt, else the first allowed class."""
        allowed = self.settings.task_classes
        if requested is None:
            suggested = task.task_class if task is not None else None
            return suggested if suggested in allowed else allowed[0]
        if requested not in allowed:
            raise ApiError(
                422,
                "unknown_task_class",
                "task_class is not one of the classes this service offers",
                allowed=list(allowed),
            )
        return requested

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

    def check_funds(self, key_id: int, required: int) -> None:
        balance = self.store.balance(key_id)
        if balance < required:
            raise ApiError(
                402,
                "insufficient_credit",
                "the key's prepaid credit does not cover the most this request can cost; add credit and retry",
                balance=balance,
                required=required,
            )

    def baseline_charge(self, cost_nano: int) -> int:
        """Micro-dollars billed for baseline calls that cost `cost_nano`: cost plus the margin, rounded up."""
        if cost_nano <= 0:
            return 0
        return -(-cost_nano * (10_000 + self.settings.baseline_margin_bps) // (10_000 * 1_000))

    def baseline_reservation(self, prompt: str) -> int:
        """The most the two baseline calls of one evaluation item can be billed at. 0 when calls are free."""
        providers = self.providers
        if providers is None or not providers.metered:
            return 0
        worst = providers.worst_case_nano(providers.trusted_model, prompt)
        return self.baseline_charge(worst + providers.worst_case_nano(self.baseline_model, prompt))

    def run(
        self,
        calls: ItemCalls,
        *,
        task_class: str | None,
        max_price: int | None,
        key_id: int | None,
        evaluation_id: str | None = None,
        train: bool = False,
        meter: bool = False,
    ) -> JobReport:
        """Runs the job, debits the key for what the job charged, stores the receipt.

        Every job is selected for from the shared statistics, read-only. Only a keyed job run with
        `train=True` (a plain `/v1/answers` call) is added to them afterwards, within the key's limits,
        and only if it was charged, ended agreed or resolved, and no call in it was stopped by a spend cap.

        With `meter` the key is neither checked nor debited here: the job is billed per job outside
        (billing.py) and its receipt still belongs to the key.

        Raises ApiError 402 before running if the key cannot cover the budget, and 429 or 503
        (nothing charged, no receipt) if the job got no answer because a spend cap stopped the calls.
        """
        providers = calls.providers
        prompt = calls.task.prompt
        with self.lock:
            class_name = self.task_class_for(task_class, calls.task)
            budget = self.budget_for(max_price)
            if key_id is not None and not meter:
                self.check_funds(key_id, budget)
            caller = model_address("vw-service:trial" if key_id is None else f"vw-service:key:{key_id}")
            self.backend.mint(caller, budget)  # the backend's token stands in for escrow; SQLite holds real credit
            offered = {address: _Adapter(calls, model) for model, address in self._addresses.items()}
            trusted_address = self._addresses[providers.trusted_model]
            class_id = self._classes[class_name]
            history, reputation = shared_state(self.store, self.settings, class_name, class_id, self._addresses)
            try:
                result = run_job(
                    self.backend, caller, prompt, class_id, budget, offered, trusted_address, self._rng,
                    history=history if self.settings.pairing == "agreement" else None, policy=self.policy,
                    reputation=reputation, record=False,
                )  # fmt: skip
            except NotEnoughProviders:
                raise ApiError(500, "no_provider_pair", "no pair of low-cost providers fits the budget") from None
            charged = sum(result.charges.values())
            assert charged + result.refund == budget, "backend conservation broken"
            status = STATUS[result.state]
            if status == "no_answer":
                assert charged == 0
                stopped = next((c.error for c in result.calls if isinstance(c.error, SpendCapExceeded)), None)
                if stopped is not None:
                    raise cap_error(stopped)

            names = {address: model for model, address in self._addresses.items()}
            lines = []
            for call in result.calls:
                text = canonical(call.answer).decode("utf-8") if call.answer is not None else ""
                lines.append(
                    ProviderLine(
                        name=names[call.provider],
                        role="trusted" if call.role == "trusted" else "low_cost",
                        answered=bool(text),
                        canonical_answer=text or None,
                        matched_final=bool(text) and answer_hash(text) == result.answer_hash,
                        charged=result.charges.get(call.provider, 0),
                        paid=result.payments.get(call.provider, 0),
                    )
                )
            receipt_id = "rcpt_" + secrets.token_urlsafe(16)
            if key_id is not None and not meter and charged > 0 and not self.store.debit(key_id, charged, receipt_id):
                raise ApiError(402, "insufficient_credit", "credit ran out while the job was running", required=charged)
            report = JobReport(
                receipt_id=receipt_id,
                job_id=result.job_id,
                mode=providers.mode,
                billed=key_id is not None,
                evaluation_id=evaluation_id,
                task_class=class_name,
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
                # From the request's own books, which also know what a failed call was booked at.
                model_cost_nano=sum(calls.cost_nano(names[call.provider]) for call in result.calls),
                trusted_baseline_nano=providers.known_cost_nano(providers.trusted_model, calls.task),
            )
            self.store.save_receipt(
                receipt_id, key_id, status, charged if key_id is not None else 0, report.receipt_body()
            )
            # Only a job the caller paid for, that ended with an answer, and that no spend cap cut short
            # says anything about the providers worth learning from.
            capped = any(isinstance(call.error, SpendCapExceeded) for call in result.calls)
            if train and key_id is not None and charged > 0 and status in ("agreed", "resolved") and not capped:
                low_cost = (names[result.provider_a], names[result.provider_b])
                judged = [
                    (names[o.provider], o.matched_final)
                    for o in self.backend.outcomes(result.job_id)
                    if names[o.provider] in low_cost
                ]
                self.store.train_record(
                    key_id, class_name, low_cost, result.state is JobState.PASSED, judged,
                    daily_cap=self.settings.train_jobs_per_key_per_class_per_day,
                    window_cap=self.settings.train_jobs_per_key_per_class_per_window,
                    window_days=self.settings.train_window_days,
                )  # fmt: skip
            return report

    # ---- trial budget ------------------------------------------------------------------

    def trial_budget_left(self) -> bool:
        return self.store.spend_today(TRIAL_BUCKET) < self.settings.trial_daily_spend_cap_nano

    def book_trial_spend(self, calls: ItemCalls) -> None:
        self.store.spend_add(TRIAL_BUCKET, calls.spent_nano)


def prompt_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()
