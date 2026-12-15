"""Where model answers come from: recorded calls (default) or a live OpenAI-compatible endpoint.

`RecordedProviders` never touches the network: it serves the recorded model outputs of the public
experiment (github.com/koko1123/agent-economy), found the same way the client replay finds them.
`LiveProviders` is implemented and tested against a mocked transport only.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from vw_client.provider import extract_answer
from vw_client.replay import DEFAULT_CALLS, POOLS, TRUSTED_MODEL, Calls, TaskRecord, load_calls, load_task_records

from .config import LiveSettings, float_usd_to_nano

LIVE_SYSTEM_PROMPT = (
    "Solve the task. You may show brief working, then finish with a final line in exactly this form:\n"
    "ANSWER: <your answer>"
)
LIVE_BUCKET = "live"
_FRAMING_TOKENS = 64  # allowance for chat framing when bounding prompt tokens from above


class UnknownPrompt(Exception):
    """Recorded mode was asked something that is not one of the recorded example tasks."""


class ProvidersUnavailable(Exception):
    """The provider set cannot serve at all (for example the recorded calls file is missing)."""


class SpendCapExceeded(Exception):
    """A live call was refused before it was made because it could exceed a spend cap."""

    def __init__(self, scope: str) -> None:
        super().__init__(f"{scope} spend cap reached")
        self.scope = scope  # "request", "key" (one API key's daily cap) or "daily" (everyone's)


@dataclass(frozen=True)
class ModelAnswer:
    text: str  # the bare answer after the ANSWER: rule; "" when the model gave none
    cost_nano: int  # real cost of this call in nano-dollars


@dataclass
class Task:
    """One prompt prepared for one request. `spent_nano` is what this request has cost so far."""

    prompt: str
    ref: int | None = None  # recorded task id
    task_class: str | None = None  # the class the provider set suggests for this prompt, if it knows one
    account: str | None = None  # whose per-key spend cap the calls count against; None for unkeyed use
    spent_nano: int = 0


@dataclass(frozen=True)
class Example:
    id: int
    task_type: str
    prompt: str
    expected: str


class SpendMeter(Protocol):
    """Model spend per UTC day, by bucket: "live" for everything, "key:<id>" for one API key."""

    def spent_today(self, bucket: str) -> int: ...
    def add(self, bucket: str, nano: int) -> None: ...


class Providers(Protocol):
    @property
    def mode(self) -> str: ...
    @property
    def low_cost_models(self) -> tuple[str, ...]: ...
    @property
    def trusted_model(self) -> str: ...
    @property
    def metered(self) -> bool: ...  # True when a call costs the operator money now (live); False for recorded

    def prepare(self, prompt: str, account: str | None = None) -> Task:
        """Raises UnknownPrompt if this provider set cannot answer the prompt at all."""
        ...

    def worst_case_nano(self, model: str, prompt: str) -> int:
        """Upper bound on what one call of `model` on this prompt can cost the operator. 0 when not metered."""
        ...

    def answer(self, model: str, task: Task) -> ModelAnswer:
        """One model call. Any exception counts as "no answer" from that model."""
        ...

    def known_cost_nano(self, model: str, task: Task) -> int | None:
        """What `model` costs on this task if that is known without calling it, else None."""
        ...

    def examples(self, limit: int, offset: int) -> list[Example]: ...


# ---- recorded ---------------------------------------------------------------------------


class RecordedProviders:
    """Answers and real per-call cost from the recorded calls file, matched by exact prompt text."""

    mode = "recorded"
    metered = False

    def __init__(
        self,
        calls: Calls,
        tasks: dict[int, TaskRecord],
        low_cost_models: tuple[str, ...] = POOLS[5],
        trusted_model: str = TRUSTED_MODEL,
    ) -> None:
        self.low_cost_models = low_cost_models
        self.trusted_model = trusted_model
        self._calls = calls
        models = (*low_cost_models, trusted_model)
        # Only tasks every model was recorded on can be served.
        self._tasks = {t: v for t, v in tasks.items() if all(t in calls.answers.get(m, {}) for m in models)}
        self._by_prompt = {record.prompt: task for task, record in self._tasks.items()}

    @classmethod
    def load(
        cls, calls_path: Path = DEFAULT_CALLS, low_cost_models: tuple[str, ...] | None = None
    ) -> RecordedProviders:
        """`low_cost_models` defaults to the client replay's pool of five."""
        if not calls_path.exists():
            raise ProvidersUnavailable(
                f"recorded calls file not found at {calls_path}; check out github.com/koko1123/agent-economy beside "
                "this repository or start the process with AGENT_ECONOMY_DIR pointing at a checkout"
            )
        pool = low_cost_models or POOLS[5]
        if len(set(pool)) < 2 or len(set(pool)) != len(pool) or TRUSTED_MODEL in pool:
            raise ProvidersUnavailable("the recorded pool needs at least two distinct low-cost models")
        calls = load_calls(calls_path, (*pool, TRUSTED_MODEL))
        empty = [model for model, per_task in calls.answers.items() if not per_task]
        if empty:
            raise ProvidersUnavailable(f"no recorded calls for {', '.join(empty)} in {calls_path}")
        count = max(max(per_task) for per_task in calls.answers.values()) + 1
        tasks = load_task_records(calls_path.resolve().parent.parent, count)
        if tasks is None:
            raise ProvidersUnavailable(f"agent_economy.real.tasks is not importable next to {calls_path}")
        return cls(calls, tasks, pool, TRUSTED_MODEL)

    def __len__(self) -> int:
        return len(self._tasks)

    def prepare(self, prompt: str, account: str | None = None) -> Task:
        task = self._by_prompt.get(prompt)
        if task is None:
            task = self._by_prompt.get(prompt.strip())
        if task is None:
            raise UnknownPrompt
        return Task(prompt=prompt, ref=task, task_class=self._tasks[task].type, account=account)

    def worst_case_nano(self, model: str, prompt: str) -> int:
        return 0  # nothing is spent when a recorded answer is served

    def answer(self, model: str, task: Task) -> ModelAnswer:
        assert task.ref is not None
        cost = float_usd_to_nano(self._calls.usd[model].get(task.ref, 0.0))
        task.spent_nano += cost
        return ModelAnswer(self._calls.answers[model].get(task.ref, ""), cost)

    def known_cost_nano(self, model: str, task: Task) -> int | None:
        assert task.ref is not None
        return float_usd_to_nano(self._calls.usd[model].get(task.ref, 0.0))

    def examples(self, limit: int, offset: int) -> list[Example]:
        ids = sorted(self._tasks)[offset : offset + limit]
        return [Example(t, self._tasks[t].type, self._tasks[t].prompt, self._tasks[t].answer) for t in ids]


# ---- live -------------------------------------------------------------------------------


class LiveProviders:
    """OpenAI-compatible `/chat/completions` over httpx, with spend caps checked before every call.

    Before a call its worst case is bounded from above (prompt bytes as tokens, the full output
    allowance) and the call is refused if that could pass the per-request cap, the calling key's
    daily cap or the daily cap for everyone.
    Afterwards the real cost from the reported token usage is added to the meter; if usage is
    missing or the call failed after being sent, the worst case is added instead.
    """

    mode = "live"
    metered = True

    def __init__(self, settings: LiveSettings, meter: SpendMeter, transport: httpx.BaseTransport | None = None) -> None:
        url = urlsplit(settings.base_url)
        loopback = url.hostname in ("127.0.0.1", "localhost", "::1")
        if url.scheme != "https" and not (url.scheme == "http" and loopback):
            raise ValueError("live base URL must be https (http is accepted for loopback only)")
        self.low_cost_models = settings.low_cost_models
        self.trusted_model = settings.trusted_model
        self._settings = settings
        self._meter = meter
        self._lock = threading.Lock()  # one upstream call at a time, so check-then-spend cannot race
        self._client = httpx.Client(
            base_url=settings.base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.api_key}"},
            timeout=settings.timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def prepare(self, prompt: str, account: str | None = None) -> Task:
        return Task(prompt=prompt, account=account)

    def known_cost_nano(self, model: str, task: Task) -> int | None:
        return None

    def examples(self, limit: int, offset: int) -> list[Example]:
        return []

    def _rates(self, model: str) -> tuple[int, int]:
        s = self._settings
        if model == s.trusted_model:
            return s.trusted_in_nano_per_mtok, s.trusted_out_nano_per_mtok
        return s.low_cost_in_nano_per_mtok, s.low_cost_out_nano_per_mtok

    def _cost(self, model: str, tokens_in: int, tokens_out: int) -> int:
        rate_in, rate_out = self._rates(model)
        return -(-(tokens_in * rate_in + tokens_out * rate_out) // 1_000_000)  # ceiling

    def worst_case_nano(self, model: str, prompt: str) -> int:
        """Upper bound: a token is at least one byte, and the output cannot exceed max_tokens."""
        tokens_in = len(prompt.encode("utf-8")) + len(LIVE_SYSTEM_PROMPT.encode("utf-8")) + _FRAMING_TOKENS
        return self._cost(model, tokens_in, self._settings.max_tokens)

    def answer(self, model: str, task: Task) -> ModelAnswer:
        if model != self.trusted_model and model not in self.low_cost_models:
            raise ValueError("unknown model")
        worst = self.worst_case_nano(model, task.prompt)
        with self._lock:
            if task.spent_nano + worst > self._settings.request_spend_cap_nano:
                raise SpendCapExceeded("request")
            key_bucket = None if task.account is None else f"key:{task.account}"
            if key_bucket and self._meter.spent_today(key_bucket) + worst > self._settings.key_daily_spend_cap_nano:
                raise SpendCapExceeded("key")
            if self._meter.spent_today(LIVE_BUCKET) + worst > self._settings.daily_spend_cap_nano:
                raise SpendCapExceeded("daily")
            cost = worst  # what is booked if anything below fails after the request went out
            try:
                response = self._client.post(
                    "/chat/completions",
                    json={
                        "model": model,
                        "max_tokens": self._settings.max_tokens,
                        "messages": [
                            {"role": "system", "content": LIVE_SYSTEM_PROMPT},
                            {"role": "user", "content": task.prompt},
                        ],
                    },
                )
                response.raise_for_status()
                body = response.json()
                usage = body.get("usage") or {}
                if isinstance(usage.get("prompt_tokens"), int) and isinstance(usage.get("completion_tokens"), int):
                    cost = self._cost(model, usage["prompt_tokens"], usage["completion_tokens"])
                content = body["choices"][0]["message"]["content"] or ""
            finally:
                task.spent_nano += cost
                self._meter.add(LIVE_BUCKET, cost)
                if key_bucket:
                    self._meter.add(key_bucket, cost)
        return ModelAnswer(extract_answer(str(content), require_marker=True), cost)
