"""A reference provider: the provider side of `vw-provider/2`, runnable by anyone.

A provider has a signing key, a way to get model answers (`ModelAccess`), and a standing bid per
task class. It answers the relayer's requests and signs the settlement messages; the contract pays
it only when its answer matches the final one. Where the answers come from is pluggable:

- `RecordedAccess`: fixed answers and costs, for tests and replays.
- `OpenAICompatibleAccess`: any OpenAI-compatible chat endpoint with an API key.
- `vw_client.mpp_access.MppAccess`: a service from the MPP directory, paid per call.

`ProviderNode` is the logic, without HTTP; `create_provider_app` wraps it in a Starlette app:

    uvicorn "my_module:app"   # where app = create_provider_app(ProviderNode(...))

What the reference provider checks before it spends anything on a job: that the authorization names
it, in the role asked; that the caller's signature on the authorization is valid; that the prompt
is the one the authorization commits to; that the job leaves enough time; that the price it would
be paid is at or under the authorization's maximum; and, when a `funds_check` is configured, that
the caller's credit at the contract is there and locked until the job expires.

Watcher duty. The contract honours only what reached the chain in time, so a provider that revealed
or answered and sees no settlement must put its own evidence on record: `postReveal` before the
reveal deadline, `postMidAnswer` or `postTrustedAnswer` before the end of the answer window
(revealDeadline + trustedWindow, one window for both). `ProviderNode.watch()`
finds such jobs five minutes before their deadline and builds the transaction, unsigned. This
program holds no way to send it: it prints the alert, keeps it in `alerts`, and serves it at
`GET /v1/alerts`; the operator signs and sends.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from .bids import StandingBid
from .canonical import answer_hash, canonical, keccak256, task_class_id
from .chat import ChatRefused, ChatResult, ChatTerms, chat_body, output_tokens, read_chat, wants_tools
from .model import Address
from .provider_protocol import (
    PROTOCOL,
    ChatReply,
    CommitReply,
    ProviderInfo,
    Quote,
    Registration,
    RevealReply,
    TrustedReply,
)
from .settlement import (
    ZERO32,
    Domain,
    JobAuthorization,
    JobSettled,
    Signer,
    commit_hash,
    commitment_of,
    from_hex,
    mid_hash,
    reveal_hash,
    to_hex,
    trusted_hash,
    valid_signature,
)

_LOG = logging.getLogger("vw_client.provider")

# What a model is told so that its answer can be read out of its output (SPEC v0.1 answer format).
ANSWER_SYSTEM_PROMPT = (
    "Solve the task. Keep any working to a few short lines, then finish with a final line in exactly this form:\n"
    "ANSWER: <your answer>"
)


_MARKER = re.compile(r"answer\s*:", re.IGNORECASE)


def read_answer(text: str, marked: bool) -> str:
    """The answer in a model's output: the rest of the line after the last ANSWER: marker when the
    model was told to write one ("" when it did not, so a cut-off chain of thought is not taken for an
    answer). Models format the marker loosely, so case is ignored ("Final Answer:"), markdown around
    it is left for `canonical` to strip ("**ANSWER:** 42"), and an answer on the next non-empty line
    after a bare marker counts."""
    if not marked:
        return text
    found = list(_MARKER.finditer(text))
    if not found:
        return ""
    lines = text[found[-1].end() :].splitlines()
    first = lines[0] if lines else ""
    if canonical(first):
        return first.strip()
    return next((line.strip() for line in lines[1:] if canonical(line)), "")


# A bare answer is a value ("41010 2", "New York"), never a sentence.
MAX_BARE_CHARS, MAX_BARE_WORDS = 48, 4
_BARE = re.compile(r"[\w$%#&+\-.,:/()|=* ]+")


def bare_answer(text: str, finish_reason: object) -> str:
    """A finished reply that is only the answer, from a model known to leave the marker out (gpt-oss reasons
    in its own channel, then often writes just `41010 2`). Only for such a model (`UpstreamService.bare_answer`):
    a refusal is short too, and two models that both answered bare could agree on one. The model must have
    stopped by itself; a cut-off reply, a sentence, several lines or an empty marker is no answer."""
    line = text.strip()
    if finish_reason not in ("stop", "end_turn") or _MARKER.search(text) or not canonical(line):
        return ""
    value = len(line) <= MAX_BARE_CHARS and len(line.split()) <= MAX_BARE_WORDS and _BARE.fullmatch(line)
    return line if value and not line.endswith(".") else ""


def output_tail(text: object, finish_reason: object = None) -> str:
    """A short, single-line view of a model output that gave no answer, for the provider's log."""
    tail = " ".join(str(text).split())[-200:] if isinstance(text, str) else type(text).__name__
    return f"finish_reason={finish_reason}, output ends: {tail!r}"


@dataclass(frozen=True)
class ModelReply:
    text: str
    cost_nano: int  # what this call cost the provider, in nano-dollars
    upstream: tuple[tuple[str, str], ...] = ()  # service, intent, reference, amount: what proves the purchase


class ModelFailure(Exception):
    """The model call failed. `cost_nano` is what it cost anyway, `upstream` what was paid for it."""

    def __init__(self, message: str, cost_nano: int = 0, upstream: tuple[tuple[str, str], ...] = ()) -> None:
        super().__init__(message)
        self.cost_nano = cost_nano
        self.upstream = upstream


class TurnOverLimit(ModelFailure):
    """A chat turn was not bought because it would cost more than the relayer allows. Nothing was paid."""


class TurnTooLate(ModelFailure):
    """A chat turn was not bought because the relayer's time for it had run out. Nothing was paid."""


class TurnBusy(ModelFailure):
    """A chat turn was not bought because the connection was taken by another turn. Nothing was paid."""


class ModelAccess(Protocol):
    def answer(self, prompt: str, task_class: str) -> ModelReply: ...


class ChatAccess(Protocol):
    """A model access that can also produce a chat turn. `most_cost_nano` is checked before anything is paid
    where the price is known beforehand (`TurnOverLimit`)."""

    def chat(
        self, request: Mapping[str, Any], max_tokens: int, most_cost_nano: int, seconds: float | None = None
    ) -> ChatResult: ...


class RecordedAccess:
    """Answers from a table: prompt -> (text, cost in nano-dollars). An unknown prompt is a failure."""

    def __init__(self, answers: Mapping[str, tuple[str, int]]) -> None:
        self._answers = dict(answers)
        self.calls = 0

    def answer(self, prompt: str, task_class: str) -> ModelReply:
        self.calls += 1
        if prompt not in self._answers:
            raise ModelFailure("no recorded answer for this prompt")
        text, cost_nano = self._answers[prompt]
        return ModelReply(text, cost_nano)

    def chat(
        self, request: Mapping[str, Any], max_tokens: int, most_cost_nano: int, seconds: float | None = None
    ) -> ChatResult:
        """The recorded answer to the last user message, as a turn. For tests and trials."""
        self.calls += 1
        last = next((m.get("content") for m in reversed(request["messages"]) if m.get("role") == "user"), None)
        if not isinstance(last, str) or last not in self._answers:
            raise ModelFailure("no recorded answer for this conversation")
        text, cost_nano = self._answers[last]
        if cost_nano > most_cost_nano:
            raise TurnOverLimit(f"the turn costs {cost_nano} nano-dollars, the limit allows {most_cost_nano}")
        return ChatResult({"role": "assistant", "content": text}, "stop", len(last) // 4, len(text) // 4, cost_nano)


class OpenAICompatibleAccess:
    """One model behind an OpenAI-compatible chat completions endpoint, paid for with an API key.

    The key is read by whoever constructs this; it is sent only as the Authorization header and is
    never logged. Cost is computed from the reported token usage and the prices given here.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        in_nano_per_mtok: int,
        out_nano_per_mtok: int,
        max_tokens: int = 1024,
        system: str | None = ANSWER_SYSTEM_PROMPT,
        http: Any = None,
        timeout: float = 120.0,
        bare: bool = False,
    ) -> None:
        import httpx

        self._bare = bare  # accept a finished reply that is only the answer (`bare_answer`)

        self._system = system
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._model = model
        self._prices = (in_nano_per_mtok, out_nano_per_mtok)
        self._max_tokens = max_tokens
        self._http = http or httpx.Client()
        self._timeout = timeout

    def answer(self, prompt: str, task_class: str) -> ModelReply:
        messages = [{"role": "user", "content": prompt}]
        if self._system:
            messages.insert(0, {"role": "system", "content": self._system})
        body = {"model": self._model, "max_tokens": self._max_tokens, "messages": messages}
        try:
            response = self._http.post(self._url, json=body, headers=self._headers, timeout=self._timeout)
            data = response.json()
            text = data["choices"][0]["message"]["content"]
            usage = data.get("usage") or {}
        except Exception as error:  # noqa: BLE001 - any failure of the endpoint is a failed call
            raise ModelFailure(f"upstream call failed: {type(error).__name__}") from None
        tokens_in, tokens_out = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
        cost = -(-(tokens_in * self._prices[0] + tokens_out * self._prices[1]) // 1_000_000)
        finish = data["choices"][0].get("finish_reason")
        answer = read_answer(text, bool(self._system)) if isinstance(text, str) else ""
        if not answer and self._bare and isinstance(text, str):
            answer = bare_answer(text, finish)
        if not answer:
            raise ModelFailure(f"upstream returned no answer: {output_tail(text, finish)}", cost)
        return ModelReply(answer, cost)

    def chat(
        self, request: Mapping[str, Any], max_tokens: int, most_cost_nano: int, seconds: float | None = None
    ) -> ChatResult:
        body = chat_body(request, model=self._model, max_tokens=max_tokens)
        # The price is only known afterwards here, so the limit is held against the most the call can cost:
        # every byte of the whole request (messages, tools and the rest; text only, see `chat.py`) as one
        # input token, and the whole output limit.
        size = len(json.dumps(body, separators=(",", ":")).encode())
        worst = -(-(size * self._prices[0] + max_tokens * self._prices[1]) // 1_000_000)
        if worst > most_cost_nano:
            raise TurnOverLimit(f"the turn can cost {worst} nano-dollars, the limit allows {most_cost_nano}")
        if seconds is not None and seconds < 2:
            raise TurnTooLate("too little time is left for this turn")
        try:
            limit = self._timeout if seconds is None else min(self._timeout, seconds)
            response = self._http.post(self._url, json=body, headers=self._headers, timeout=limit)
            data = response.json()
        except Exception as error:  # noqa: BLE001 - any failure of the endpoint is a failed call
            raise ModelFailure(f"upstream call failed: {type(error).__name__}") from None
        read = read_chat(data)
        if read is None:
            raise ModelFailure("upstream returned no turn")
        message, finish, tokens_in, tokens_out = read
        cost = -(-(tokens_in * self._prices[0] + tokens_out * self._prices[1]) // 1_000_000)
        return ChatResult(message, finish, tokens_in, tokens_out, cost)


class ProviderError(Exception):
    """A request the provider refuses. Becomes `{"error": {"code", "message"}}`."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class _Call:
    """One upstream call, and the jobs that used its answer."""

    task_class: str
    cost_nano: int
    text: str | None
    upstream: tuple[tuple[str, str], ...] = ()
    jobs: dict[bytes, int] = field(default_factory=dict)  # job key -> the job's expiry
    judged: bool = False


@dataclass
class _Job:
    auth: JobAuthorization
    role: str  # "A" | "B" | "trusted"
    task_class: str
    call: _Call
    price: int
    salt: bytes = ZERO32
    commit: CommitReply | None = None
    reveal: RevealReply | None = None
    reveal_counterparty: bytes = ZERO32
    reveal_commit: CommitReply | None = None  # the counterparty's signed commit this provider revealed against
    trusted: TrustedReply | None = None  # the signed answer of a job in which this node is mid or trusted
    trusted_commitments: tuple[bytes, bytes] = (ZERO32, ZERO32)
    acted_at: int = 0  # when it revealed or answered
    alerted: bool = False


@dataclass(frozen=True)
class WatchAlert:
    """A job this provider revealed or answered that is not settled shortly before its deadline, with
    the transaction that puts the provider's evidence on record. Unsigned: somebody else must send it."""

    job_key: bytes
    function: str  # "postReveal" | "postMidAnswer" | "postTrustedAnswer"
    deadline: int  # the transaction must be included before this time
    raised_at: int
    chain_id: int
    sender: Address | None  # who must send it; None: anyone
    to: Address
    data: bytes
    simulation: str = "not simulated"

    def to_json(self) -> dict[str, Any]:
        return {
            "job_key": to_hex(self.job_key), "function": self.function, "deadline": self.deadline,
            "raised_at": self.raised_at, "seconds_left": self.deadline - self.raised_at,
            "simulation": self.simulation,
            "transaction": {
                "chainId": self.chain_id, "from": to_hex(self.sender) if self.sender else None,
                "to": to_hex(self.to), "data": to_hex(self.data), "value": "0x0",
            },
        }  # fmt: skip

    def text(self) -> str:
        return (
            f"UNSETTLED JOB {to_hex(self.job_key)}: send {self.function} within {self.deadline - self.raised_at} s "
            f"(before unix time {self.deadline}) or this provider can be settled around and not paid. "
            f"chain {self.chain_id}, from {to_hex(self.sender) if self.sender else 'any account'}, "
            f"to {to_hex(self.to)}, value 0, simulation: {self.simulation}, data {to_hex(self.data)}"
        )


class JobCheck:
    """Whether the settlement contract backs a job, read from the contract before any model call.

    `reader` is anything with the contract's views (`ChainSettlement`, `MemorySettlement`). Returns None
    when the job is backed, else the reason. Any failure to read is a refusal: the check fails closed.

    Checked: the contract's fee is within the job's `maxFeeBps`; the nonce is unused; the trusted provider
    is on the contract's trusted allowlist; when this provider is the job's mid provider, that it is on the
    contract's mid allowlist (a separate list: without it its answer can neither decide nor be paid); the
    caller's credit covers this job's budget on top of the budgets of
    the caller's other open jobs this provider knows of; that credit is locked until at least `expiry`.
    The caller's signature on the authorization is checked by the node itself before this runs.
    """

    def __init__(self, reader: Any) -> None:
        self._reader = reader

    def __call__(self, auth: JobAuthorization, open_budget: int, role: str = "low_cost") -> str | None:
        reader = self._reader
        try:
            if reader.fee_bps() > auth.max_fee_bps:
                return "fee_above_max"
            if reader.flat_fee() > auth.max_flat_fee:
                return "flat_fee_above_max"
            if reader.is_nonce_used(auth.caller, auth.nonce):
                return "nonce_used"
            if not reader.is_trusted_provider(auth.trusted_provider):
                return "trusted_provider_not_allowlisted"
            if role == "mid" and not (auth.has_mid and reader.is_mid_provider(auth.mid_provider)):
                return "mid_provider_not_allowlisted"
            if reader.credit_of(auth.token, auth.caller) < auth.budget + open_budget:
                return "insufficient_credit"
            if reader.locked_until(auth.token, auth.caller) < auth.expiry:
                return "credit_not_locked"
        except Exception:  # noqa: BLE001 - whatever went wrong reading the chain, the job is not known to be backed
            return "contract_unreadable"
        return None


@dataclass(frozen=True)
class Limits:
    """Per caller, at one provider."""

    new_jobs_per_minute: int = 120
    max_open_exposure: int = 5_000_000  # base units this provider may be owed by one caller's unsettled jobs
    max_open_jobs: int = 500
    # `prepare` runs the model before any signed, funded job exists: nobody owes the provider for it. These
    # bound what that can cost: model calls made for prepare per hour, for one caller and for all callers.
    # 0 for both: prepare is not offered.
    prepares_per_caller_per_hour: int = 60
    prepares_per_hour: int = 600
    chats_per_minute: int = 120  # chat turns, all relayers together

    def __post_init__(self) -> None:
        if self.new_jobs_per_minute <= 0 or self.max_open_exposure <= 0 or self.max_open_jobs <= 0:
            raise ValueError("limits must be positive")
        if self.prepares_per_caller_per_hour < 0 or self.prepares_per_hour < 0:
            raise ValueError("prepare limits cannot be negative")
        if self.chats_per_minute <= 0:
            raise ValueError("chats_per_minute must be positive")


class ProviderNode:
    """The provider side of the protocol. Thread-safe; model calls run outside the lock.

    A model call costs this provider money, so before one is made: the request must come from a relayer
    holding this node's access token (the HTTP app checks it), the job authorization must be validly
    signed by the caller, the contract must back the job (`funds_check`, see `JobCheck`), and the caller
    must be within its rate limit and its cap on unsettled exposure. A node without a `funds_check`
    refuses to be built unless `allow_unfunded_jobs` is set, which is for tests and recorded answers only.
    """

    def __init__(
        self,
        *,
        signer: Signer,
        domain: Domain,
        token: Address,
        task_classes: tuple[str, ...],
        roles: tuple[str, ...],
        family: str,
        access: ModelAccess,
        bid: StandingBid,
        clock: Callable[[], float] = time.time,
        outcome_source: Callable[[bytes], JobSettled | None] | None = None,
        funds_check: Callable[[JobAuthorization, int, str], str | None] | None = None,
        allow_unfunded_jobs: bool = False,
        limits: Limits | None = None,
        access_token: str | None = None,
        quote_ttl: int = 300,
        min_time_left: int = 5,
        trusted_window: int | Callable[[], int] | None = None,
        watch_margin: int = 300,
        on_alert: Callable[[WatchAlert], None] | None = None,
        simulate: Callable[[Address | None, bytes], str] | None = None,
        name: str = "",
        model: str = "",
        chat: ChatTerms | None = None,
        chat_access: ChatAccess | None = None,
    ) -> None:
        # Chat turns may be bought through another access than answers are (`chat_access`), so that a long
        # turn does not keep a job waiting for the same connection. Without one, the answers' access is used.
        if chat is not None and chat_access is None:
            if not callable(getattr(access, "chat", None)):
                raise ValueError("refusing to start: this model access cannot produce chat turns")
            chat_access = access  # type: ignore[assignment]
        self.chat_terms = chat
        self.chat_access = chat_access if chat is not None else None
        self._chats: list[float] = []  # times of recent chat turns
        if funds_check is None and not allow_unfunded_jobs:
            raise ValueError(
                "refusing to start: a provider needs a funds check (see JobCheck), or allow_unfunded_jobs=True "
                "for tests: without one anybody could make it pay for model calls nobody will pay it for"
            )
        if access_token is not None and len(access_token) < 32:
            raise ValueError("refusing to start: the relayer access token must be at least 32 characters")
        self.access_token = access_token or secrets.token_urlsafe(32)
        self.limits = limits or Limits()
        self._recent: dict[Address, list[float]] = {}  # caller -> times of its recent new jobs
        self._open: dict[Address, dict[bytes, tuple[int, int, int]]] = {}  # caller -> job -> (expiry, owed, budget)
        self.signer = signer
        self.address = signer.address
        self.domain = domain
        self.token = token
        self.task_classes = task_classes
        self.roles = roles
        self.family = family
        self.name, self.model = name, model  # shown in the market's list
        self.access = access
        self.bid = bid
        self._clock = clock
        self._outcome_source = outcome_source
        self._funds_check = funds_check
        self._quote_ttl = quote_ttl
        self._min_time_left = min_time_left
        self._lock = threading.Lock()
        self._jobs: dict[bytes, _Job] = {}
        self._calls: dict[tuple[Address, bytes], _Call] = {}  # (caller, spec hash) -> the call made for it
        self._prepared: list[tuple[float, Address]] = []  # model calls made for `prepare`: when, for which caller
        self._quotes: dict[str, Quote] = {}
        self.spent_nano = 0  # every upstream call, whatever became of the job
        # Watcher duty. Without a known trusted window the shortest one the contract allows is assumed,
        # which makes the alert early, never late.
        self._trusted_window = trusted_window
        self._watch_margin = watch_margin
        self._on_alert = on_alert
        self._simulate = simulate
        self.alerts: list[WatchAlert] = []

    # ---- identity ---------------------------------------------------------------------------

    def info(self) -> ProviderInfo:
        return ProviderInfo(
            self.address, self.roles, self.task_classes, self.family, self.domain.chain_id,
            self.domain.verifying_contract, self.token, self.name, self.model,
            self.chat_terms if self.chat_unavailable() is None else None,
        )  # fmt: skip

    def chat_unavailable(self) -> str | None:
        """Why this provider cannot buy a chat turn now (it then leaves `chat` out of what it says of itself,
        so that no relayer sends it one), or None. Asked of the chat access; one without the method always can."""
        check = getattr(self.chat_access, "chat_unavailable", None)
        if self.chat_terms is None or not callable(check):
            return None if self.chat_terms is not None else "chat turns are not offered"
        try:
            reason = check()
        except Exception as error:  # noqa: BLE001 - a health check that fails says unhealthy
            return f"the chat access health check failed: {type(error).__name__}"
        return str(reason) if reason else None

    # ---- chat -------------------------------------------------------------------------------

    def chat(self, request: Mapping[str, Any], max_price: int, seconds: float | None = None) -> ChatReply:
        """One chat turn for a relayer that holds this node's access token. The model is paid only for a turn
        whose price stays at or under `max_price`, and only while the relayer still waits (`seconds`); the price
        is this provider's cost of the turn and its margin. Nothing here is signed and no contract pays for it
        (see `chat.py`). A turn that was paid for and came to nothing is `paid_no_turn`: the relayer then knows
        that asking another provider would pay a second time for what may be the request's own fault."""
        terms, access = self.chat_terms, self.chat_access
        if terms is None or access is None:
            raise ProviderError("chat_not_offered", "this provider does not serve chat turns", 404)
        try:
            if wants_tools(request) and not terms.tools:
                raise ProviderError("tools_not_offered", "this provider's model does not take tools", 409)
            limit = output_tokens(request, terms.max_tokens)
            chat_body(request, model="", max_tokens=limit)  # refuses a malformed request before the rate count
        except ChatRefused as error:
            raise ProviderError("bad_request", str(error)) from None
        if max_price <= 0:
            raise ProviderError("price_above_max", "max_price must be positive", 409)
        now = self._clock()
        with self._lock:
            self._chats = [t for t in self._chats if t > now - 60]
            if len(self._chats) >= self.limits.chats_per_minute:
                raise ProviderError("rate_limited", "too many chat turns; try again shortly", 429)
            self._chats.append(now)
        try:
            result = access.chat(request, limit, terms.most_cost_nano(max_price), seconds)
        except TurnOverLimit as refusal:
            raise ProviderError("price_above_max", str(refusal), 409) from None
        except TurnTooLate as late:
            raise ProviderError("too_late", str(late), 504) from None
        except TurnBusy as busy:
            raise ProviderError("busy", str(busy), 503) from None
        except ModelFailure as failure:
            with self._lock:
                self.spent_nano += failure.cost_nano
            _LOG.warning("chat turn failed: %s", failure)
            if failure.cost_nano > 0:
                raise ProviderError("paid_no_turn", "the model was paid and returned no turn", 502) from None
            raise ProviderError("no_turn", "the model returned no turn", 502) from None
        with self._lock:
            self.spent_nano += result.cost_nano
        # An access that learns the cost only afterwards can come out above the maximum: the maximum is charged.
        price = min(terms.price(result.cost_nano), max_price)
        return ChatReply(
            result.message, result.finish_reason, result.tokens_in, result.tokens_out, price, result.cost_nano, result.upstream
        )

    def unavailable(self) -> str | None:
        """Why this provider cannot buy a model call now, or None when it can. Asked of the model access
        (`MppAccess.unavailable`: an open breaker, the daily cap reached, a spent session channel that
        cannot be replaced); an access without the method is always available."""
        check = getattr(self.access, "unavailable", None)
        if not callable(check):
            return None
        try:
            reason = check()
        except Exception as error:  # noqa: BLE001 - a health check that fails says unhealthy
            return f"the model access health check failed: {type(error).__name__}"
        return str(reason) if reason else None

    def registration(self, endpoint: str) -> Registration:
        """A signed registration for a relayer."""
        unsigned = Registration(
            self.address, endpoint, self.task_classes, self.roles, self.family, int(self._clock()),
            access_token=self.access_token,
        )  # fmt: skip
        signature = self.signer.sign_digest(unsigned.digest(self.domain))
        return Registration(
            unsigned.provider, unsigned.endpoint, unsigned.task_classes, unsigned.roles, unsigned.family,
            unsigned.issued_at, signature, self.access_token,
        )  # fmt: skip

    def authorized(self, presented: str) -> bool:
        """Whether a request carries this node's access token: only relayers it registered with have it."""
        return hmac.compare_digest(presented.encode(), self.access_token.encode())

    # ---- quote ------------------------------------------------------------------------------

    def quote(self, task_class: str) -> Quote:
        self._known_class(task_class)
        self.refresh()
        now = int(self._clock())
        with self._lock:
            held = self._quotes.get(task_class)
            if held is None or held.valid_until - now < self._quote_ttl // 2:
                unsigned = Quote(
                    self.address, task_class_id(task_class), self.token, self.bid.price(task_class),
                    now + self._quote_ttl,
                )  # fmt: skip
                held = Quote(
                    unsigned.provider, unsigned.task_class, unsigned.token, unsigned.price, unsigned.valid_until,
                    self.signer.sign_digest(unsigned.digest(self.domain)),
                )  # fmt: skip
                self._quotes[task_class] = held
            return held

    def _known_class(self, task_class: str) -> None:
        if task_class not in self.task_classes:
            raise ProviderError("unknown_task_class", "this provider does not serve that task class")

    def _price_for(self, task_class: str, max_price: int) -> int:
        """The price to sign for a job: the standing bid, or a quote still in force if that is lower.
        Refuses a job whose maximum is under both."""
        now = int(self._clock())
        with self._lock:
            price = self.bid.price(task_class)
            held = self._quotes.get(task_class)
            if held is not None and held.valid_until >= now:
                price = min(price, held.price)
        if price > max_price:
            raise ProviderError("price_above_max", f"this provider's price is {price}, the job allows {max_price}", 409)
        return price

    # ---- shared checks ----------------------------------------------------------------------

    def _check(self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str, role: str) -> None:
        self._known_class(task_class)
        wanted = role if role in ("mid", "trusted") else "low_cost"
        if wanted not in self.roles:
            raise ProviderError("role_not_offered", f"this provider does not act as {wanted}")
        named = {"A": auth.provider_a, "B": auth.provider_b, "mid": auth.mid_provider, "trusted": auth.trusted_provider}[role]
        if named != self.address:
            raise ProviderError("not_named", "the authorization does not name this provider in that role")
        if auth.token != self.token or auth.task_class != task_class_id(task_class):
            raise ProviderError("wrong_job", "token or task class differs from what this provider serves")
        if auth.spec_hash != keccak256(prompt.encode("utf-8")):
            raise ProviderError("wrong_prompt", "the prompt is not the one the authorization commits to")
        now = int(self._clock())
        deadline = auth.expiry if role in ("mid", "trusted") else auth.reveal_deadline
        if deadline - now < self._min_time_left:
            raise ProviderError("too_late", "the job does not leave enough time", 409)
        if not valid_signature(auth.caller, self.domain.digest(auth.job_key()), caller_signature):
            raise ProviderError("bad_caller_signature", "the caller's signature on the authorization is not valid")
        owed = {
            "A": auth.max_price_a, "B": auth.max_price_b, "mid": auth.max_price_mid, "trusted": auth.max_price_trusted,
        }[role]  # fmt: skip
        open_budget = self._admit(auth, owed)
        if self._funds_check is not None:
            reason = self._funds_check(auth, open_budget, wanted)
            if reason is not None:
                self._forget(auth)
                raise ProviderError("job_not_backed", f"the settlement contract does not back this job: {reason}", 409)

    def _open_jobs(self, caller: Address, now: int) -> dict[bytes, tuple[int, int, int]]:
        """The caller's jobs that could still be settled: not expired and not seen settled. Lock held."""
        jobs = self._open.get(caller, {})
        for job_key, (expiry, _, _) in list(jobs.items()):
            if now >= expiry or self._outcome(job_key)[0] is not None:
                del jobs[job_key]
        return jobs

    def _outcome(self, job_key: bytes) -> tuple[JobSettled | None, bool]:
        """(the job's settlement, whether the chain could be read). An unreadable chain is not "unsettled"."""
        if self._outcome_source is None:
            return None, False
        try:
            return self._outcome_source(job_key), True
        except Exception as error:  # noqa: BLE001 - a node error; asked again later
            _LOG.warning("settlement of job %s could not be read: %s", to_hex(job_key), type(error).__name__)
            return None, False

    def _admit(self, auth: JobAuthorization, owed: int) -> int:
        """Rate limit and exposure cap for the job's caller. Returns the budgets of the caller's other
        open jobs. The job is counted from here on; `_forget` takes it out again if it is then refused."""
        now = self._clock()
        job_key = auth.job_key()
        with self._lock:
            recent = [t for t in self._recent.get(auth.caller, []) if now - t < 60]
            if len(recent) >= self.limits.new_jobs_per_minute:
                self._recent[auth.caller] = recent
                raise ProviderError("caller_rate_limited", "too many new jobs from this caller", 429)
            jobs = self._open_jobs(auth.caller, int(now))
            others = {key: value for key, value in jobs.items() if key != job_key}
            exposure = sum(value[1] for value in others.values())
            if len(others) >= self.limits.max_open_jobs or exposure + owed > self.limits.max_open_exposure:
                raise ProviderError("caller_exposure_cap", "this caller has too much unsettled work here", 429)
            self._recent[auth.caller] = [*recent, now]
            self._open.setdefault(auth.caller, {})[job_key] = (auth.expiry, owed, auth.budget)
            return sum(value[2] for value in others.values())

    def _forget(self, auth: JobAuthorization) -> None:
        with self._lock:
            self._open.get(auth.caller, {}).pop(auth.job_key(), None)

    def prepare(self, caller: Address, prompt: str, task_class: str) -> bool:
        """Runs the model for this caller's prompt before any job exists and says whether the answer is
        usable. Nothing about the answer leaves the provider. The work is unbacked (no authorization, no
        funds checked), so it is limited per caller and in total; a prompt already answered costs nothing
        and is not counted."""
        return self.prepare_report(caller, prompt, task_class)[0]

    def prepare_report(self, caller: Address, prompt: str, task_class: str) -> tuple[bool, _Call, bool]:
        """`prepare`, with the call behind the answer and whether this request paid for it (False when an
        earlier request on the same prompt already had), so a relayer can account for calls it never used."""
        self._known_class(task_class)
        limits = self.limits
        if limits.prepares_per_caller_per_hour == 0 or limits.prepares_per_hour == 0:
            raise ProviderError("prepare_not_offered", "this provider answers only for a signed job", 409)
        key = (caller, keccak256(prompt.encode("utf-8")))
        now = self._clock()
        with self._lock:
            call = self._calls.get(key)
            if call is None:
                self._prepared = [(t, who) for t, who in self._prepared if now - t < 3600]
                mine = sum(who == caller for _, who in self._prepared)
                if mine >= limits.prepares_per_caller_per_hour or len(self._prepared) >= limits.prepares_per_hour:
                    raise ProviderError("prepare_limit", "too many answers asked for before a job was signed", 429)
                self._prepared.append((now, caller))
        paid_now = call is None
        if call is None:
            call = self._call_made(key, prompt, task_class)
        return call.text is not None and bool(canonical(call.text)), call, paid_now

    def _call_for(self, auth: JobAuthorization, prompt: str, task_class: str) -> _Call:
        """The upstream call for this caller and prompt: made once, reused by a later job on the same
        prompt and by the job that follows a `prepare`, so one answer is bought once."""
        return self._call_made((auth.caller, auth.spec_hash), prompt, task_class)

    def _call_made(self, key: tuple[Address, bytes], prompt: str, task_class: str) -> _Call:
        with self._lock:
            call = self._calls.get(key)
        if call is not None:
            return call
        try:
            reply = self.access.answer(prompt, task_class)
            call = _Call(task_class, reply.cost_nano, reply.text, reply.upstream)
        except ModelFailure as failure:
            print(f"model call failed ({task_class}): {failure}", flush=True)
            call = _Call(task_class, failure.cost_nano, None, failure.upstream)
        except Exception as error:  # noqa: BLE001 - model access is pluggable code; any failure is a missing answer
            print(f"model call failed ({task_class}): {type(error).__name__}: {error}", flush=True)
            call = _Call(task_class, 0, None)
        with self._lock:
            existing = self._calls.get(key)
            if existing is not None:  # two requests raced; the second call was still paid for
                self.spent_nano += call.cost_nano
                self.bid.observe_cost(task_class, call.cost_nano)
                return existing
            self._calls[key] = call
            self.spent_nano += call.cost_nano
            self.bid.observe_cost(task_class, call.cost_nano)
        return call

    def _answer_text(self, call: _Call) -> str:
        if call.text is None or not canonical(call.text):
            raise ProviderError("no_answer", "the model gave no usable answer", 502)
        return call.text

    # ---- commit, reveal, trusted ------------------------------------------------------------

    def commit(
        self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str, blank_ok: bool = False
    ) -> CommitReply:
        role = "A" if auth.provider_a == self.address else "B"
        job_key = auth.job_key()
        with self._lock:
            known = self._jobs.get(job_key)
        if known is not None and known.commit is not None:
            return known.commit
        self._check(auth, caller_signature, prompt, task_class, role)
        try:
            price = self._price_for(task_class, auth.max_price_a if role == "A" else auth.max_price_b)
        except ProviderError:
            self._forget(auth)
            raise
        call = self._call_for(auth, prompt, task_class)
        usable = call.text is not None and bool(canonical(call.text))
        if not usable and not blank_ok:
            # No usable answer: decline, so that the relayer can ask another provider. A commitment that is
            # never opened would hold the job, the other provider and the caller until the reveal deadline.
            self._forget(auth)
            raise ProviderError("no_answer", "the model gave no usable answer", 502)
        with self._lock:
            call.jobs[job_key] = auth.expiry
        salt = secrets.token_bytes(32)
        if usable:
            assert call.text is not None
            digest = answer_hash(call.text)
        else:
            # Asked to commit all the same (`blank_ok`: the job has no other pair, and the contract needs
            # both commitments to settle it at all). The provider commits to a value it will never open; it
            # is then recorded as "did not reveal" and is not paid.
            digest = keccak256(b"no answer" + secrets.token_bytes(32))
        commitment = commitment_of(job_key, self.address, digest, salt)
        signature = self.signer.sign_digest(self.domain.digest(commit_hash(job_key, self.address, price, commitment)))
        reply = CommitReply(job_key, price, commitment, signature, call.upstream)
        with self._lock:
            self._jobs[job_key] = _Job(auth, role, task_class, call, price, salt, commit=reply)
        return reply

    def reveal(self, job_key: bytes, counterparty: CommitReply) -> RevealReply:
        with self._lock:
            job = self._jobs.get(job_key)
        if job is None or job.commit is None or job.role in ("mid", "trusted"):
            raise ProviderError("unknown_job", "this provider has no commitment for that job", 404)
        if job.reveal is not None:
            if job.reveal_counterparty != counterparty.commitment:
                raise ProviderError("already_revealed", "already revealed against another commitment", 409)
            return job.reveal
        auth = job.auth
        if int(self._clock()) >= auth.reveal_deadline:
            raise ProviderError("too_late", "the reveal deadline has passed", 409)
        other = auth.provider_b if job.role == "A" else auth.provider_a
        other_max = auth.max_price_b if job.role == "A" else auth.max_price_a
        commit_digest = self.domain.digest(commit_hash(job_key, other, counterparty.price, counterparty.commitment))
        if (
            counterparty.commitment == ZERO32
            or counterparty.price > other_max
            or not valid_signature(other, commit_digest, counterparty.signature)
        ):
            # Revealing against a commitment the counterparty did not sign would let a relayer learn this
            # answer and then have the counterparty copy it.
            raise ProviderError("bad_counterparty_commit", "the counterparty's commitment is not signed by it")
        text = self._answer_text(job.call)
        digest = answer_hash(text)
        struct = reveal_hash(job_key, self.address, job.price, digest, job.salt, counterparty.commitment)
        reply = RevealReply(job_key, text, digest, job.salt, job.price, self.signer.sign_digest(self.domain.digest(struct)))
        with self._lock:
            job.reveal = reply
            job.reveal_counterparty = counterparty.commitment
            job.reveal_commit = counterparty
            job.acted_at = int(self._clock())
        return reply

    def trusted(
        self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str,
        commit_a: CommitReply, commit_b: CommitReply,
    ) -> TrustedReply:  # fmt: skip
        """Answers only when it holds both low-cost providers' signed commitments, and signs them: an
        answer made by a provider after seeing this one opens a different commitment and is not paid."""
        return self._answer("trusted", auth, caller_signature, prompt, task_class, commit_a, commit_b)

    def mid(
        self, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str,
        commit_a: CommitReply, commit_b: CommitReply,
    ) -> TrustedReply:  # fmt: skip
        """The middle rung: the same exchange as `trusted`, signed as a MidAnswer. The contract pays a
        mid provider only when its answer equals the final one, and lets it decide only together with
        a low-cost provider that committed to the same answer before seeing it."""
        return self._answer("mid", auth, caller_signature, prompt, task_class, commit_a, commit_b)

    def _answer(
        self, role: str, auth: JobAuthorization, caller_signature: bytes, prompt: str, task_class: str,
        commit_a: CommitReply, commit_b: CommitReply,
    ) -> TrustedReply:  # fmt: skip
        job_key = auth.job_key()
        with self._lock:
            known = self._jobs.get(job_key)
        if known is not None and known.trusted is not None:
            if known.role != role or known.trusted_commitments != (commit_a.commitment, commit_b.commitment):
                raise ProviderError("already_answered", "already answered against other commitments", 409)
            return known.trusted
        self._check(auth, caller_signature, prompt, task_class, role)
        for provider, max_price, held in (
            (auth.provider_a, auth.max_price_a, commit_a),
            (auth.provider_b, auth.max_price_b, commit_b),
        ):
            digest = self.domain.digest(commit_hash(job_key, provider, held.price, held.commitment))
            if held.commitment == ZERO32 or held.price > max_price or not valid_signature(provider, digest, held.signature):
                self._forget(auth)
                raise ProviderError("bad_commit", "both low-cost providers' signed commitments are required")
        try:
            price = self._price_for(task_class, auth.max_price_mid if role == "mid" else auth.max_price_trusted)
        except ProviderError:
            self._forget(auth)
            raise
        call = self._call_for(auth, prompt, task_class)
        with self._lock:
            call.jobs[job_key] = auth.expiry
        text = self._answer_text(call)
        digest = answer_hash(text)
        struct = (mid_hash if role == "mid" else trusted_hash)(job_key, price, commit_a.commitment, commit_b.commitment, digest)
        reply = TrustedReply(job_key, text, digest, price, self.signer.sign_digest(self.domain.digest(struct)), call.upstream)
        with self._lock:
            self._jobs[job_key] = _Job(
                auth, role, task_class, call, price, trusted=reply,
                trusted_commitments=(commit_a.commitment, commit_b.commitment), acted_at=int(self._clock()),
            )  # fmt: skip
        return reply

    # ---- watcher duty -----------------------------------------------------------------------

    def _window(self) -> int:
        from .settlement import MIN_TRUSTED_WINDOW

        window = self._trusted_window
        try:
            value = window() if callable(window) else window
        except Exception:  # noqa: BLE001 - the contract cannot be read: assume the shortest window
            value = None
        return MIN_TRUSTED_WINDOW if value is None else int(value)

    def _evidence(self, job: _Job) -> tuple[str, int, Address | None, bytes] | None:
        """The function, its deadline, who must send it and its calldata; None when there is nothing to post."""
        from .settlement_backend import post_mid_answer_calldata, post_reveal_calldata, post_trusted_answer_calldata

        auth = job.auth
        if job.trusted is not None:
            deadline = min(auth.reveal_deadline + self._window(), auth.expiry)
            a, b = job.trusted_commitments
            build = post_mid_answer_calldata if job.role == "mid" else post_trusted_answer_calldata
            data = build(auth, job.trusted.price, a, b, job.trusted.answer_hash, job.trusted.signature)
            return ("postMidAnswer" if job.role == "mid" else "postTrustedAnswer"), deadline, None, data
        if job.reveal is not None and job.commit is not None and job.reveal_commit is not None:
            other = job.reveal_commit
            data = post_reveal_calldata(
                auth, job.price, job.reveal.answer_hash, job.salt, other.price, other.commitment,
                job.reveal.signature, job.commit.signature, other.signature,
            )  # fmt: skip
            return "postReveal", auth.reveal_deadline, self.address, data
        return None

    def watch(self) -> list[WatchAlert]:
        """Raises an alert, once, for every job this provider revealed or answered that is not settled
        `watch_margin` seconds (five minutes) before the deadline of its evidence. When the job left
        less time than that, the alert comes halfway between the reveal or answer and the deadline.
        Whether a job is settled is read from the chain (`outcome_source`); without one, or when the
        chain cannot be read, the job counts as not settled. Nothing is sent from here."""
        now = int(self._clock())
        with self._lock:
            candidates = [(key, job) for key, job in self._jobs.items() if not job.alerted and job.acted_at]
        raised = []
        for job_key, job in candidates:
            evidence = self._evidence(job)
            if evidence is None:
                continue
            function, deadline, sender, data = evidence
            due = max(deadline - self._watch_margin, job.acted_at + (deadline - job.acted_at) // 2)
            if now < due or now >= deadline:
                continue
            settled, _ = self._outcome(job_key)
            with self._lock:
                if job.alerted:
                    continue
                job.alerted = True
            if settled is not None:
                continue
            simulation = "not simulated"
            if self._simulate is not None:
                try:
                    simulation = self._simulate(sender, data)
                except Exception as error:  # noqa: BLE001 - the alert matters more than its simulation
                    simulation = f"could not be simulated ({type(error).__name__})"
            alert = WatchAlert(
                job_key, function, deadline, now, self.domain.chain_id, sender, self.domain.verifying_contract,
                data, simulation,
            )  # fmt: skip
            raised.append(alert)
            with self._lock:
                self.alerts.append(alert)
            _LOG.critical("%s", alert.text())
            if self._on_alert is not None:
                self._on_alert(alert)
        return raised

    # ---- outcomes: what the bid learns from --------------------------------------------------

    def refresh(self) -> None:
        """Judges every call whose fate is now known: paid if any of its jobs settled with a payment
        to this provider; not paid once all of its jobs have settled without one or expired. A job whose
        settlement could not be read is judged later, never as unpaid."""
        if self._outcome_source is None:
            return
        now = int(self._clock())
        with self._lock:
            open_calls = [call for call in self._calls.values() if not call.judged and call.jobs]
        for call in open_calls:
            paid = False
            pending = False
            for job_key, expiry in list(call.jobs.items()):
                event, readable = self._outcome(job_key)
                if event is not None:
                    paid = paid or event.paid(self.address) > 0
                elif now < expiry or not readable:
                    pending = True
            if paid or not pending:
                with self._lock:
                    if not call.judged:
                        call.judged = True
                        self.bid.observe_outcome(call.task_class, paid)

    def settled(self, job_key: bytes) -> bool:
        """The relayer says a job settled. Nothing is taken on its word: the outcome is looked up."""
        self.refresh()
        with self._lock:
            return job_key in self._jobs


def _auth_request(body: Mapping[str, Any]) -> tuple[JobAuthorization, bytes, str, str]:
    try:
        auth = JobAuthorization.from_json(body["authorization"])
        signature = from_hex(body["caller_signature"])
        prompt, task_class = body["prompt"], body["task_class"]
    except (KeyError, TypeError, ValueError):
        raise ProviderError("bad_request", "authorization, caller_signature, prompt and task_class are required") from None
    if not isinstance(prompt, str) or not isinstance(task_class, str):
        raise ProviderError("bad_request", "prompt and task_class must be strings")
    return auth, signature, prompt, task_class


def create_provider_app(node: ProviderNode, max_body_bytes: int = 256 * 1024, max_chat_bytes: int = 4 * 1024 * 1024) -> Any:
    """The HTTP face of a `ProviderNode`. Needs starlette (extra `market`)."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    def endpoint(handler: Callable[[dict[str, Any]], dict[str, Any]], limit: int = max_body_bytes) -> Any:
        def run(request: Request, raw: bytes) -> JSONResponse:
            try:
                presented = request.headers.get("authorization", "")
                if handler is not info and not (presented.startswith("Bearer ") and node.authorized(presented[7:])):
                    raise ProviderError("unauthorized", "this provider takes work only from relayers it registered with", 401)

                body = json.loads(raw) if raw else {}
                if not isinstance(body, dict):
                    raise ProviderError("bad_request", "the body must be a JSON object")
                return JSONResponse(handler(body))
            except ProviderError as error:
                return JSONResponse({"error": {"code": error.code, "message": error.message}}, status_code=error.status)
            except ValueError:
                return JSONResponse({"error": {"code": "bad_request", "message": "not valid JSON"}}, status_code=400)

        async def route(request: Request) -> JSONResponse:
            from starlette.concurrency import run_in_threadpool

            raw = await request.body()
            if len(raw) > limit:
                return JSONResponse({"error": {"code": "too_large", "message": "body too large"}}, status_code=413)
            return await run_in_threadpool(run, request, raw)

        return route

    def info(_: dict[str, Any]) -> dict[str, Any]:
        # Identity is public. While no model call can be bought it answers 503 with the reason instead,
        # so that a health check (the runner's /healthz) and a relayer see the provider as unavailable.
        reason = node.unavailable()
        if reason is not None:
            raise ProviderError("unavailable", reason, 503)
        return node.info().to_json()

    def quote(body: dict[str, Any]) -> dict[str, Any]:
        return node.quote(str(body.get("task_class", ""))).to_json()

    def prepare(body: dict[str, Any]) -> dict[str, Any]:
        try:
            caller, prompt, task_class = from_hex(body["caller"], 20), body["prompt"], body["task_class"]
        except (KeyError, TypeError, ValueError):
            raise ProviderError("bad_request", "caller, prompt and task_class are required") from None
        if not isinstance(prompt, str) or not isinstance(task_class, str):
            raise ProviderError("bad_request", "prompt and task_class must be strings")
        ready, call, paid_now = node.prepare_report(caller, prompt, task_class)
        # What the answer cost, so the relayer can count a paid call whose provider ends up in no job.
        return {"ready": ready, "paid_now": paid_now, "cost_nano": call.cost_nano, "upstream": dict(call.upstream)}

    def commit(body: dict[str, Any]) -> dict[str, Any]:
        return node.commit(*_auth_request(body), blank_ok=body.get("blank_ok") is True).to_json()

    def reveal(body: dict[str, Any]) -> dict[str, Any]:
        try:
            job_key = from_hex(body["job_key"], 32)
            counterparty = CommitReply.from_json({"job_key": body["job_key"], **body["counterparty"]})
        except (KeyError, TypeError, ValueError):
            raise ProviderError("bad_request", "job_key and counterparty are required") from None
        return node.reveal(job_key, counterparty).to_json()

    def answered(body: dict[str, Any], answer: Any) -> dict[str, Any]:
        request = _auth_request(body)
        try:
            job_key = body["authorization"] and to_hex(request[0].job_key())
            commits = [CommitReply.from_json({"job_key": job_key, **body["commits"][side]}) for side in ("a", "b")]
        except (KeyError, TypeError, ValueError):
            raise ProviderError("bad_request", "commits.a and commits.b are required") from None
        reply: TrustedReply = answer(*request, commits[0], commits[1])
        return reply.to_json()

    def trusted(body: dict[str, Any]) -> dict[str, Any]:
        return answered(body, node.trusted)

    def mid(body: dict[str, Any]) -> dict[str, Any]:
        return answered(body, node.mid)

    def chat(body: dict[str, Any]) -> dict[str, Any]:
        request = body.get("request")
        seconds = body.get("seconds")
        try:
            max_price = int(body["max_price"])
        except (KeyError, TypeError, ValueError):
            raise ProviderError("bad_request", "request and max_price are required") from None
        if not isinstance(request, dict):
            raise ProviderError("bad_request", "request must be an object")
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, int | float) or seconds <= 0):
            raise ProviderError("bad_request", "seconds must be a positive number")
        return node.chat(request, max_price, seconds).to_json()

    def alerts(_: dict[str, Any]) -> dict[str, Any]:
        node.watch()
        return {"alerts": [alert.to_json() for alert in node.alerts]}

    def settled(body: dict[str, Any]) -> dict[str, Any]:
        try:
            job_key = from_hex(body["job_key"], 32)
        except (KeyError, TypeError, ValueError):
            raise ProviderError("bad_request", "job_key is required") from None
        return {"known": node.settled(job_key)}

    return Starlette(
        routes=[
            Route("/v1/provider", endpoint(info), methods=["GET"]),
            Route("/v1/quote", endpoint(quote), methods=["POST"]),
            Route("/v1/prepare", endpoint(prepare), methods=["POST"]),
            Route("/v1/commit", endpoint(commit), methods=["POST"]),
            Route("/v1/reveal", endpoint(reveal), methods=["POST"]),
            Route("/v1/mid", endpoint(mid), methods=["POST"]),
            Route("/v1/trusted", endpoint(trusted), methods=["POST"]),
            Route("/v1/settled", endpoint(settled), methods=["POST"]),
            Route("/v1/chat", endpoint(chat, max_chat_bytes), methods=["POST"]),
            Route("/v1/alerts", endpoint(alerts), methods=["GET"]),
        ]
    )


__all__ = [
    "ANSWER_SYSTEM_PROMPT",
    "PROTOCOL",
    "ChatAccess",
    "JobCheck",
    "Limits",
    "ModelAccess",
    "ModelFailure",
    "ModelReply",
    "OpenAICompatibleAccess",
    "ProviderError",
    "ProviderNode",
    "RecordedAccess",
    "TurnBusy",
    "TurnOverLimit",
    "TurnTooLate",
    "WatchAlert",
    "create_provider_app",
]
