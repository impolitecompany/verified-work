"""Model answers bought from an MPP directory service, one payment per call, under hard limits.

`MppAccess` is a `ModelAccess` for the reference provider. It sends a chat completion request to a
service of the MPP directory through pympp's payment transport, which answers the service's 402
challenge with a credential and retries. What this module adds on top of pympp:

- `SpendLimits`, all three required: a daily cap, a most-per-call price and a session deposit cap.
  `MppAccess` cannot be constructed without them, and a payment that would break one is refused
  before a credential exists.
- the payment intent is chosen per service: `charge` (one on-chain transfer per call) or
  `session` (a channel opened once, then off-chain vouchers). Only challenges of the configured
  intent, in an allowed currency, on the expected chain, are paid.
- the amount actually paid per call, taken from the challenge that was paid and confirmed by the
  service's `Payment-Receipt`, and the receipt's reference (for a charge, the transaction hash).
- for `session`, a channel that cannot pay for another call is closed cooperatively and replaced
  while the process runs (`SessionChannels`), and `unavailable()` says when no call can be bought.

The payer's key never appears here: the caller passes pympp client methods already bound to an
account (`tempo_methods` and `tempo_session` build them from an environment variable name), and
nothing in this module logs or stores a key.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .chat import ChatResult, chat_body, read_chat
from .provider_server import (
    ANSWER_SYSTEM_PROMPT,
    ModelFailure,
    ModelReply,
    TurnBusy,
    TurnOverLimit,
    TurnTooLate,
    bare_answer,
    output_tail,
    read_answer,
)

TEMPO_MAINNET = 4217
TOKEN_FIELDS = ("max_tokens", "max_completion_tokens")
TEMPO_TESTNET = 42431
OUSD = "0x20c0000000000000000000006a37da5c996874be"
USDC_E = "0x20c000000000000000000000b9537d11c60e8b50"
NANO_PER_UNIT = 1_000  # 6-decimal dollar tokens
INTENTS = ("charge", "session")
CHAT_BREAKER = "#chat"  # added to a service's name: the breaker chat turns go by
MIN_CHAT_SECONDS = 2.0  # with less time left than this, a chat turn is not paid for
CHAT_LOCK_SECONDS = 2.0  # how long a chat turn waits for a connection another turn is using


class SpendRefused(Exception):
    """A payment was not made because it would break a limit."""


@dataclass(frozen=True)
class SpendLimits:
    """All in the token's base units (6 decimals: 1_000_000 is one dollar). All required."""

    daily_cap: int
    per_call_max: int
    session_deposit_cap: int
    # How much of the daily cap chat turns may take. Chat is asked for by whoever holds an account, in
    # conversations of any length, so it has its own ceiling and cannot use up what jobs are paid from.
    chat_daily_cap: int = 0  # 0: no chat turn is paid for

    def __post_init__(self) -> None:
        chat = self.chat_daily_cap
        if not isinstance(chat, int) or isinstance(chat, bool) or chat < 0:
            raise ValueError("refusing to start: chat_daily_cap must be a whole number of base units, 0 or more")
        for name in ("daily_cap", "per_call_max", "session_deposit_cap"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"refusing to start: {name} must be a positive integer of base units")
        if self.per_call_max > self.daily_cap or self.session_deposit_cap > self.daily_cap or chat > self.daily_cap:
            raise ValueError(
                "refusing to start: per_call_max, session_deposit_cap and chat_daily_cap must not exceed daily_cap"
            )


class SpendLedger:
    """What was spent today (UTC), against the limits. Shared by every `MppAccess` of one payer."""

    def __init__(
        self,
        limits: SpendLimits,
        clock: Callable[[], float] = time.time,
        *,
        max_consecutive_refusals: int = 3,
        refusal_cooldown: int = 3_600,
        trial_timeout: int = 600,
    ) -> None:
        if isinstance(max_consecutive_refusals, bool) or min(max_consecutive_refusals, refusal_cooldown, trial_timeout) < 1:
            raise ValueError(
                "refusing to start: max_consecutive_refusals, refusal_cooldown and trial_timeout must be positive"
            )
        self.limits = limits
        self.max_consecutive_refusals = max_consecutive_refusals
        self.refusal_cooldown = refusal_cooldown
        self.trial_timeout = trial_timeout
        self._trials: dict[str, float] = {}  # service -> when the one trial payment after a cooldown began
        self._clock = clock
        self._lock = threading.Lock()
        self._day = -1
        self._spent = 0
        self._chat_spent = 0  # the part of `_spent` that paid for chat turns
        self.total = 0
        self._refusals: dict[str, tuple[int, float]] = {}  # service -> consecutive refusals, time of the last

    def _roll(self) -> None:
        day = int(self._clock()) // 86_400
        if day != self._day:
            self._day, self._spent, self._chat_spent = day, 0, 0

    def reserve(self, amount: int, chat: bool = False) -> None:
        """Counts `amount` as spent, or raises. Called before a credential is created. A payment for a chat
        turn (`chat`) must also fit under the chat ceiling."""
        with self._lock:
            self._roll()
            if amount <= 0:
                raise SpendRefused("a payment must have a positive amount")
            if amount > self.limits.per_call_max:
                raise SpendRefused(f"{amount} is over the per-call maximum {self.limits.per_call_max}")
            if chat and self._chat_spent + amount > self.limits.chat_daily_cap:
                raise SpendRefused(f"{amount} would take today's chat spend over its cap {self.limits.chat_daily_cap}")
            if self._spent + amount > self.limits.daily_cap:
                raise SpendRefused(f"{amount} would take today's spend over the daily cap {self.limits.daily_cap}")
            self._spent += amount
            self._chat_spent += amount if chat else 0
            self.total += amount

    # There is no way to give a reservation back, on purpose. Once a credential has been created the
    # amount is spent as far as this ledger can know: a charge credential is a signed transfer in the
    # service's hands, which it can submit now or later whatever it answered, and a session voucher is
    # redeemable the same way. A balance or log read that shows no transfer yet proves nothing about the
    # next block, so no read made here would be proof, and the upstream's own word (a 402) is not either.

    # -- the circuit breaker: one per upstream service, shared by every access of this payer --

    def admit(self, service: str) -> None:
        """Called once before a call that may pay; raises while the service's breaker is open. After the
        cooldown exactly one call is let through as a trial, decided here under the lock, and every other
        caller is refused until that trial ends in `delivered`, `refused` or `abandoned` (or, should its
        caller have died, until `trial_timeout` has passed). A refused trial opens the breaker for
        another cooldown."""
        with self._lock:
            count, last = self._refusals.get(service, (0, 0.0))
            if count < self.max_consecutive_refusals:
                return
            now = self._clock()
            if now < last + self.refusal_cooldown:
                raise SpendRefused(
                    f"{service} took {count} payments in a row without delivering; no payment to it until "
                    f"{int(last + self.refusal_cooldown)} (unix time)"
                )
            began = self._trials.get(service)
            if began is not None and now < began + self.trial_timeout:
                raise SpendRefused(
                    f"{service} took {count} payments in a row without delivering and one trial payment is under way"
                )
            self._trials[service] = now

    def refused(self, service: str) -> None:
        """A credential went to the service and no usable answer came back for it."""
        with self._lock:
            count, _ = self._refusals.get(service, (0, 0.0))
            self._refusals[service] = (count + 1, self._clock())
            self._trials.pop(service, None)

    def delivered(self, service: str) -> None:
        """A paid call returned a usable answer."""
        with self._lock:
            self._refusals.pop(service, None)
            self._trials.pop(service, None)

    def abandoned(self, service: str) -> None:
        """An admitted call ended without a credential being created: nothing learned, the next may try."""
        with self._lock:
            self._trials.pop(service, None)

    def consecutive_refusals(self, service: str) -> int:
        with self._lock:
            return self._refusals.get(service, (0, 0.0))[0]

    def unavailable(self, service: str) -> str | None:
        """Why no call to `service` can be paid now, or None when one can: its breaker is open, or a
        call at the per-call maximum would take today's spend over the daily cap."""
        with self._lock:
            self._roll()
            count, last = self._refusals.get(service, (0, 0.0))
            if count >= self.max_consecutive_refusals and self._clock() < last + self.refusal_cooldown:
                return f"the breaker for {service} is open until {int(last + self.refusal_cooldown)} (unix time)"
            if self._spent + self.limits.per_call_max > self.limits.daily_cap:
                return "today's spend is within one call of the daily cap"
            return None

    @property
    def spent_today(self) -> int:
        with self._lock:
            self._roll()
            return self._spent

    @property
    def chat_spent_today(self) -> int:
        with self._lock:
            self._roll()
            return self._chat_spent


@dataclass(frozen=True)
class UpstreamService:
    """One model at one directory service."""

    service: str  # the directory id, for example "openrouter"
    url: str  # the chat completions endpoint
    model: str  # the model id that service expects
    intent: str = "charge"
    max_tokens: int = 1024
    shape: str = "openai"  # "openai": {model, messages, max_tokens}; "anthropic": the Messages API shape
    currencies: tuple[str, ...] = (OUSD, USDC_E)
    chain_id: int = TEMPO_MAINNET
    system: str | None = ANSWER_SYSTEM_PROMPT  # None: the prompt goes as it is and the whole output is the answer
    # More fields for the request body, such as OpenRouter's {"provider": {"sort": "throughput"}}. They
    # can never replace the model, the messages or the token limit.
    extra: tuple[tuple[str, Any], ...] = ()
    bare_answer: bool = False  # this model may leave the ANSWER: marker out (see `bare_answer`)
    nonce_header: str = ""  # a header this service wants a new random value in with every request
    token_field: str = "max_tokens"  # what this service calls the output limit: "max_completion_tokens" at some

    def __post_init__(self) -> None:
        if self.intent not in INTENTS:
            raise ValueError(f"intent must be one of {INTENTS}")
        if self.shape not in ("openai", "anthropic"):
            raise ValueError("shape must be 'openai' or 'anthropic'")
        if not self.url.startswith("https://") and not self.url.startswith("http://127.0.0.1"):
            raise ValueError("an upstream service must be https")
        if self.nonce_header and not re.fullmatch(r"[Xx]-[A-Za-z0-9-]{1,60}", self.nonce_header):
            raise ValueError("nonce_header must be the name of an X- header")
        if self.token_field not in TOKEN_FIELDS:
            raise ValueError(f"token_field must be one of {TOKEN_FIELDS}")
        if {name for name, _ in self.extra} & {"model", "messages", *TOKEN_FIELDS, "system", "stream"}:
            raise ValueError("extra request fields cannot set model, messages, max_tokens, system or stream")

    def body(self, prompt: str) -> dict[str, Any]:
        body: dict[str, Any] = dict(self.extra) | {"model": self.model, self.token_field: self.max_tokens}
        messages = [{"role": "user", "content": prompt}]
        if self.system and self.shape == "anthropic":
            body["system"] = self.system
        elif self.system:
            messages.insert(0, {"role": "system", "content": self.system})
        return body | {"messages": messages}

    def chat_body(self, request: Mapping[str, Any], max_tokens: int) -> dict[str, Any]:
        """The body of a chat turn: the caller's conversation as it is, without the answer instructions."""
        if self.shape != "openai":
            raise ModelFailure("chat turns need a service of the openai shape")
        return chat_body(request, model=self.model, max_tokens=max_tokens, token_field=self.token_field, extra=dict(self.extra))

    def text_of(self, data: Any) -> str | None:
        data = unwrapped(data)
        try:
            if self.shape == "anthropic":
                text = "".join(part["text"] for part in data["content"] if part.get("type") == "text")
                finish = data.get("stop_reason")
            else:
                text = data["choices"][0]["message"]["content"]
                finish = data["choices"][0].get("finish_reason")
        except (KeyError, IndexError, TypeError):
            return None
        if not isinstance(text, str):
            return None
        answer = read_answer(text, bool(self.system))
        return answer or (bare_answer(text, finish) if self.bare_answer else "") or None

    def why_no_text(self, data: Any) -> str:
        """Why `text_of` found no answer in this response, for the provider's log."""
        if not isinstance(data, dict):
            return "the body was not JSON"
        data = unwrapped(data)
        try:
            if self.shape == "anthropic":
                text = "".join(part.get("text", "") for part in data["content"] if isinstance(part, dict))
                return output_tail(text, data.get("stop_reason"))
            choice = data["choices"][0]
            return output_tail(choice["message"].get("content"), choice.get("finish_reason"))
        except (KeyError, IndexError, TypeError, AttributeError):
            return f"no message in the body, keys {sorted(data)[:8]}"


def unwrapped(data: Any) -> Any:
    """The model's response out of a `{"success": true, "data": {...}}` envelope, which some resellers put
    around it. Anything else is returned as it is."""
    inner = data.get("data") if isinstance(data, dict) else None
    return inner if isinstance(inner, dict) and not {"choices", "content"} & set(data) else data


def usage_of(data: Any) -> str:
    """Token counts of a chat or messages response, for the provider's log ("" parts when absent)."""
    data = unwrapped(data)
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return "no usage"
    out = usage.get("completion_tokens", usage.get("output_tokens"))
    details = usage.get("completion_tokens_details")
    thinking = details.get("reasoning_tokens") if isinstance(details, dict) else None
    return f"tokens in {usage.get('prompt_tokens', usage.get('input_tokens'))}, out {out}, reasoning {thinking}"


@dataclass(frozen=True)
class Payment:
    """One upstream payment, as far as the client can know it."""

    service: str
    intent: str
    amount: int  # base units, from the challenge that was paid
    currency: str
    recipient: str
    reference: str  # from the Payment-Receipt: for a charge the transaction hash; "" when no receipt came
    confirmed: bool  # a success receipt came back

    def as_upstream(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            sorted(
                {
                    "service": self.service,
                    "intent": self.intent,
                    "amount": str(self.amount),
                    "currency": self.currency,
                    "recipient": self.recipient,
                    "reference": self.reference,
                    "confirmed": "true" if self.confirmed else "false",
                }.items()
            )
        )


def _receipt_fields(header: str | None) -> dict[str, Any]:
    """The JSON object in a Payment-Receipt header (unpadded base64url), or {} when it is not one."""
    if not header:
        return {}
    try:
        raw = header.strip()
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


class MppAccess:
    """`ModelAccess` over one `UpstreamService`. Calls are serialized: one payment at a time.

    With `channels` (the session intent, see `tempo_session`), each call first closes any channel that
    cannot pay for another call, so that the call opens a fresh one instead of failing."""

    def __init__(
        self,
        service: UpstreamService,
        methods: Sequence[Any],
        ledger: SpendLedger,
        *,
        inner: Any = None,
        timeout: float = 120.0,
        channels: SessionChannels | None = None,
    ) -> None:
        if not isinstance(ledger, SpendLedger):
            raise ValueError("refusing to start: MppAccess needs a SpendLedger with all three limits")  # noqa: TRY004
        if not methods:
            raise ValueError("refusing to start: no payment method")
        from urllib.parse import urlsplit

        from mpp.client import PaymentTransport

        self.service = service
        self.ledger = ledger
        self.channels = channels
        self._inner = inner
        self._timeout = timeout
        self._refusal: SpendRefused | None = None
        self._selected: tuple[int, str, str] | None = None  # amount, currency, recipient of the offer being paid
        self._most: int | None = None  # the most this call may pay, in base units, when its caller set one
        self._over: int | None = None  # an offer turned down only for being over `_most`
        self._chat = False  # the call being made is a chat turn: it is held to the chat ceiling as well
        self._deadline: float | None = None  # a chat turn: when its relayer stops waiting (monotonic)
        self._late = False  # an offer was turned down only because that time had all but run out
        self._call_lock = threading.Lock()
        parts = urlsplit(service.url)
        self._transport = PaymentTransport(
            methods=list(methods),
            inner=inner,
            allowed_origins=[f"{parts.scheme}://{parts.netloc}"],  # a redirect elsewhere is never paid
            order_challenges=self._order,
            max_payment_retries=1,
        )
        self.payments: list[Payment] = []
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="mpp-access", daemon=True)
        self._thread.start()

    # The one gate every payment passes: pympp calls this with the offers it could pay and pays the
    # first one returned. Offers of another intent, currency or chain are dropped; the first that fits
    # the limits is reserved in the ledger. Returning nothing pays nothing.
    def _order(self, candidates: Sequence[Any]) -> Sequence[Any]:
        service = self.service
        allowed = {currency.lower() for currency in service.currencies}
        refusal: SpendRefused | None = None
        for candidate in candidates:
            challenge = candidate.challenge
            request = challenge.request if isinstance(challenge.request, dict) else {}
            raw_details = request.get("methodDetails")
            details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
            currency = str(request.get("currency", "")).lower()
            if challenge.intent != service.intent or currency not in allowed:
                continue
            if details.get("chainId") is not None and int(details["chainId"]) != service.chain_id:
                continue
            try:
                amount = int(request["amount"])
                if self._most is not None and amount > self._most:
                    self._over = amount
                    continue
                if self._deadline is not None and self._deadline - time.monotonic() < MIN_CHAT_SECONDS:
                    self._late = True  # the unpaid request took the time there was: nothing is paid now
                    continue
                self.ledger.reserve(amount, self._chat)
            except SpendRefused as error:
                refusal = error
                continue
            except (KeyError, TypeError, ValueError):
                continue
            self._selected = (amount, currency, str(request.get("recipient", "")))
            return [candidate]
        self._refusal = refusal
        return []

    async def _fetch(self, body: dict[str, Any], timeout: float | None = None) -> Any:
        import httpx

        # One value per call: the unpaid request and its paid retry carry the same.
        headers = {self.service.nonce_header: secrets.token_hex(16)} if self.service.nonce_header else {}
        async with httpx.AsyncClient(transport=self._transport) as client:
            send = client.post(self.service.url, json=body, headers=headers, timeout=timeout or self._timeout)
            # With a time limit of its own the whole exchange ends by then, unpaid request and paid retry
            # together: the per-request timeout alone would allow each of them that long.
            return await (send if timeout is None else asyncio.wait_for(send, timeout))

    async def _send_unpaid(self, request: Any) -> Any:
        """Sends a request without payment handling: a 402 is returned, never answered."""
        import httpx

        if self._inner is not None:
            response = await self._inner.handle_async_request(request)
            await response.aread()
            return response
        async with httpx.AsyncClient() as client:
            return await client.send(request)

    def _replace_spent_channels(self, body: dict[str, Any]) -> None:
        """Closes every session channel that cannot pay for another call (see `SessionChannels`).
        Runs inside the call lock, so no voucher of this access is being signed meanwhile."""
        channels = self.channels
        if channels is None or not channels.spent():
            return
        work = channels.close_spent(self.service.url, body, self._send_unpaid)
        try:
            asyncio.run_coroutine_threadsafe(work, self._loop).result(channels.close_timeout)
        except Exception as error:  # noqa: BLE001 - the call goes on; health reports a channel left spent
            print(f"session channel replacement failed: {type(error).__name__}: {error}", flush=True)

    def unavailable(self) -> str | None:
        """Why this access cannot buy a call now, or None: the service's breaker is open, the daily
        cap is reached, or a spent session channel could not be replaced. `/v1/provider` reports it."""
        reason = self.ledger.unavailable(self.service.service)
        if reason is None and self.channels is not None:
            reason = self.channels.unavailable()
        return reason

    def answer(self, prompt: str, task_class: str) -> ModelReply:
        with self._call_lock:
            name = self.service.service
            data, cost_nano, payment = self._paid(self.service.body(prompt), task_class)
            text = self.service.text_of(data)
            if text is None:
                self.ledger.refused(name)  # paid, and nothing usable came back: the same as any other refusal
                raise ModelFailure(
                    f"upstream returned no answer: {self.service.why_no_text(data)}", cost_nano, payment.as_upstream()
                )
            self.ledger.delivered(name)  # only now: an answer was extracted
            return ModelReply(text, cost_nano, payment.as_upstream())

    def chat(
        self, request: Mapping[str, Any], max_tokens: int, most_cost_nano: int, seconds: float | None = None
    ) -> ChatResult:
        """One chat turn, paid like an answer. An offer above `most_cost_nano` is not paid (`TurnOverLimit`),
        and nothing is paid once fewer than `MIN_CHAT_SECONDS` of `seconds` are left (`TurnTooLate`).

        What a chat turn does to the breaker is kept apart from jobs (its own name, `<service>#chat`), and only
        what the service does wrong counts there: a refused payment, or an error of its own (5xx). An error
        the request may have caused, a turn with nothing in it and a timeout do not. The conversation is the
        caller's, so a caller could otherwise shut the service off for everybody."""
        body = self.service.chat_body(request, max_tokens)
        deadline = None if seconds is None else time.monotonic() + seconds
        # Turns through one connection go one at a time. One that finds it taken does not wait long: its
        # relayer has other providers, and its time is short.
        if not self._call_lock.acquire(timeout=CHAT_LOCK_SECONDS if seconds is None else min(CHAT_LOCK_SECONDS, max(0.0, seconds))):
            raise TurnBusy("this provider is busy with another turn")
        try:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left < MIN_CHAT_SECONDS:
                raise TurnTooLate("too little time is left for this turn")
            self._deadline = deadline
            breaker = self.service.service + CHAT_BREAKER
            data, cost_nano, payment = self._paid(body, "chat", most_cost_nano // NANO_PER_UNIT, breaker, left)
            read = read_chat(unwrapped(data))
            if read is None:
                self.ledger.abandoned(breaker)
                raise ModelFailure("upstream returned no turn", cost_nano, payment.as_upstream())
            self.ledger.delivered(breaker)
            message, finish, tokens_in, tokens_out = read
            return ChatResult(message, finish, tokens_in, tokens_out, cost_nano, payment.as_upstream())
        finally:
            self._deadline = None
            self._call_lock.release()

    def chat_unavailable(self) -> str | None:
        """Why no chat turn can be bought now, or None: the chat breaker is open, or the chat ceiling is reached."""
        reason = self.ledger.unavailable(self.service.service + CHAT_BREAKER)
        limits = self.ledger.limits
        if reason is None and self.ledger.chat_spent_today + limits.per_call_max > limits.chat_daily_cap:
            reason = "today's chat spend is within one call of its cap"
        return reason

    def _paid(
        self, body: dict[str, Any], label: str, most: int | None = None, breaker: str | None = None,
        timeout: float | None = None,
    ) -> tuple[Any, int, Payment]:  # fmt: skip
        """Sends one request and pays for it: (the response body or None, what was paid in nano-dollars, the
        payment). Called inside the call lock. The caller tells the ledger whether the paid response was of use
        (`delivered` or `refused`); every way of not getting a paid response is settled with the ledger here.
        `breaker` is set for a chat turn: the name its breaker goes by (see `chat`)."""
        chat = breaker is not None
        self._chat = chat
        self._selected = None
        self._refusal = None
        self._most, self._over, self._late = most, None, False
        name = breaker or self.service.service
        self._replace_spent_channels(body)
        try:
            self.ledger.admit(name)  # an open breaker: not even the unpaid request is made
        except SpendRefused as error:
            raise ModelFailure(f"upstream not paid: {error}") from None
        began = time.monotonic()
        future = asyncio.run_coroutine_threadsafe(self._fetch(body, timeout), self._loop)
        try:
            response = future.result((timeout or self._timeout) + (5 if chat else 60))
        except Exception as error:  # noqa: BLE001 - whatever went wrong, the question is what was paid
            # The exchange must not go on after this call gave up on it: it would pay later, when the state it
            # reads belongs to the next call. Cancelled, and waited for, before the lock is let go.
            future.cancel()
            self._stopped(future)
            selected = self._selected
            if selected is None:
                self.ledger.abandoned(name)
                if self._late and self._refusal is None:
                    raise TurnTooLate("too little time was left to pay for this turn") from None
                if self._over is not None and self._refusal is None:
                    raise TurnOverLimit(f"the service asks {self._over} for this turn, the limit allows {most}") from None
                reason = str(self._refusal) if self._refusal else type(error).__name__
                raise ModelFailure(f"upstream not paid: {reason}") from None
            # A credential may have been sent: the outcome is unknown, so the amount stays counted.
            if chat:
                self.ledger.abandoned(name)  # most likely the turn ran out of time, which the request decides
            else:
                self.ledger.refused(name)
            unknown = self._record(selected, "", False)
            raise ModelFailure(
                f"upstream failed after payment: {type(error).__name__}", selected[0] * NANO_PER_UNIT, unknown.as_upstream()
            ) from None
        selected = self._selected
        if selected is None:
            self.ledger.abandoned(name)
            if self._over is not None and self._refusal is None:
                raise TurnOverLimit(f"the service asks {self._over} for this turn, the limit allows {most}")
            reason = str(self._refusal) if self._refusal else f"status {response.status_code}, no payable offer"
            raise ModelFailure(f"upstream not paid: {reason}")
        receipt = _receipt_fields(response.headers.get("payment-receipt"))
        confirmed = receipt.get("status") == "success"
        payment = self._record(selected, str(receipt.get("reference", "")), confirmed)
        cost_nano = payment.amount * NANO_PER_UNIT
        if response.status_code == 402 and not confirmed:
            # The service says it refused the credential. That is its word only: it holds a signed
            # payment and may have taken it, or may yet. The amount stays counted as spent, so a
            # service that takes payment and answers 402 runs into the caps like any other spending,
            # and into the breaker.
            self.ledger.refused(name)
            raise ModelFailure("upstream refused the payment after a credential was sent", cost_nano, payment.as_upstream())
        if response.status_code >= 400:
            if chat and response.status_code < 500:
                self.ledger.abandoned(name)  # the service did not like the request, which is the caller's
            else:
                self.ledger.refused(name)
            raise ModelFailure(f"upstream answered {response.status_code} after payment", cost_nano, payment.as_upstream())
        try:
            data = response.json()
        except ValueError:
            data = None
        print(
            f"model call ({label}): {round((time.monotonic() - began) * 1000)} ms, "
            f"status {response.status_code}, {usage_of(data)}",
            flush=True,
        )
        return data, cost_nano, payment

    def _stopped(self, future: Any) -> None:
        """Waits, briefly, until a cancelled exchange has really ended."""
        if future.done() and not future.cancelled():
            return
        # The cancellation is delivered on the loop; whatever is queued behind it there runs after it.
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), self._loop).result(5)

    def _record(self, selected: tuple[int, str, str], reference: str, confirmed: bool) -> Payment:
        amount, currency, recipient = selected
        payment = Payment(self.service.service, self.service.intent, amount, currency, recipient, reference, confirmed)
        self.payments.append(payment)
        return payment

    def close(self) -> None:
        async def shut() -> None:
            await self._transport.aclose()

        try:
            asyncio.run_coroutine_threadsafe(shut(), self._loop).result(10)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)


class FileChannelKv:
    """A JSON file as the key-value backend of pympp's session channel store, so that a restarted
    process finds the channel it opened and keeps signing vouchers on it instead of opening another
    and leaving the first deposit locked. One file per provider process: pympp keys a channel by payee,
    token, escrow and chain, not by payer, so two processes must never share a file. Writes go to a
    temporary file that replaces the old one. A file that cannot be read is an error, never treated as
    empty: forgetting a channel strands its deposit."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._read()  # refuse to start on a damaged file

    def _read(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            raise ValueError(f"refusing to start: the channel store {self.path} cannot be read ({error})") from None
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise ValueError(f"refusing to start: the channel store {self.path} is not a JSON object of strings")
        return data

    def _write(self, data: dict[str, str]) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(json.dumps(data, indent=1, sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._read().get(key)

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._write(self._read() | {key: value})

    def delete(self, key: str) -> None:
        with self._lock:
            data = self._read()
            if data.pop(key, None) is not None:
                self._write(data)

    def items(self) -> dict[str, str]:
        with self._lock:
            return self._read()


@dataclass(frozen=True)
class ChannelClose:
    """What became of one spent session channel."""

    channel_id: str
    cumulative: int  # base units its vouchers authorize, all of it the service's
    deposit: int  # base units locked when it was last seen
    closed: bool  # the service confirmed a cooperative close: deposit - cumulative went back to the payer
    detail: str


class SessionChannels:
    """One provider's session payment method and the channels it has open.

    pympp's `max_deposit` caps both a channel's deposit and the total its vouchers may authorize, so
    once a channel's vouchers authorize more than `session_deposit_cap - per_call_max` it cannot pay
    for another call: pympp refuses the voucher, and it never closes the channel or opens another by
    itself. `close_spent` does that. For each spent channel, under pympp's per-channel lock (the one
    every automatic voucher takes), it asks the service for a fresh challenge with one unpaid request,
    signs a cooperative close at the cumulative amount already authorized, and POSTs it; the service
    settles that amount and the rest of the deposit returns to the payer. pympp removes the channel
    from the store when it signs the close, and `close_spent` removes it when no close could be signed,
    so in every case the next call opens a fresh channel. A close that the service did not confirm
    leaves at most `per_call_max` of the old deposit unauthorized and locked in escrow until the service
    closes the channel or the payer requests the close on chain and withdraws after the grace period.

    The one case left alone is a channel whose top-up outcome pympp marked unknown: pympp refuses to
    replace it until it is reconciled, so `unavailable()` reports it and the provider shows unhealthy.
    """

    close_timeout = 120.0  # seconds for the challenge request and a close, retried once on a fresh challenge

    def __init__(
        self,
        *,
        account: Any,
        service: UpstreamService,
        limits: SpendLimits,
        expected_recipients: Sequence[str] | None = None,
        kv: FileChannelKv | None = None,
    ) -> None:
        from decimal import Decimal
        from urllib.parse import urlsplit

        from mpp.methods.tempo.session.client import SessionMethod, create_channel_store, create_json_channel_store

        self.cap = limits.session_deposit_cap
        self.headroom = limits.per_call_max
        parts = urlsplit(service.url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.store: Any = create_json_channel_store(kv) if kv is not None else create_channel_store()
        self._lock = threading.Lock()
        self._open: dict[str, Any] = {}  # channel scope key -> the latest ChannelEntry pympp reported
        self._stuck: dict[str, str] = {}  # channel id -> why a spent channel could not be replaced
        self.closes: list[ChannelClose] = []
        if kv is not None:
            self._load(kv)
        self.method = SessionMethod(
            account=account, max_deposit=str(Decimal(self.cap) / Decimal(10**6)),
            allowed_chain_ids=[service.chain_id], currencies=list(service.currencies), origin=self.origin,
            expected_recipients=list(expected_recipients) if expected_recipients else None,
            channel_store=self.store, on_channel_update=self._note,
        )  # fmt: skip
        self.client_method = self.method.client_method()

    def _load(self, kv: FileChannelKv) -> None:
        from mpp.methods.tempo.session.client._store import deserialize_entry, entry_key

        for key, value in kv.items().items():
            if not key.startswith("chan:"):
                continue
            try:
                entry = deserialize_entry(json.loads(value))
            except (ValueError, KeyError, TypeError):
                continue
            if entry.opened:
                self._open[entry_key(entry)] = entry

    def _note(self, entry: Any) -> None:
        """pympp's `on_channel_update`: every open, voucher, top-up and close of a channel."""
        from mpp.methods.tempo.session.client._store import entry_key

        with self._lock:
            if entry.opened:
                self._open[entry_key(entry)] = entry
            else:
                self._open.pop(entry_key(entry), None)

    def _is_spent(self, entry: Any) -> bool:
        return bool(entry.cumulative_amount + self.headroom > self.cap)

    def spent(self) -> list[Any]:
        """The open channels that cannot pay for another call at the per-call maximum."""
        with self._lock:
            return [entry for entry in self._open.values() if self._is_spent(entry)]

    def unavailable(self) -> str | None:
        with self._lock:
            if not self._stuck:
                return None
            channel, reason = next(iter(self._stuck.items()))
            return f"session channel {channel} is spent and cannot be replaced: {reason}"

    async def close_spent(self, url: str, body: dict[str, Any], send: Callable[[Any], Any]) -> list[ChannelClose]:
        """Closes every spent channel and drops it from the store. `send` makes an unpaid request;
        `body` is sent once, unpaid, to get a fresh challenge from the service."""
        from mpp.methods.tempo.session.client._store import delete_channel, entry_key, store_get, store_lock

        done: list[ChannelClose] = []
        challenges: list[Any] | None = None
        for seen in self.spent():
            key = entry_key(seen)
            async with store_lock(self.store, f"channel:{key}"):
                current = await store_get(self.store, key)
                if current is None or not current.opened or current.channel_id.lower() != seen.channel_id.lower():
                    self._forget(key, seen.channel_id)  # closed or replaced meanwhile: nothing to do twice
                    continue
                if not self._is_spent(current):
                    continue
                if current.uncertain_top_up:
                    # pympp keeps such a channel in the store, closed or not, and refuses to open another
                    # in its place, so closing it would leave the provider signing on a closed channel.
                    reason = "its last top-up has an unknown outcome; reconcile it, then restart"
                    with self._lock:
                        self._stuck[current.channel_id] = reason
                    print(f"session channel {current.channel_id} is spent and {reason}", flush=True)
                    continue
                if challenges is None:
                    challenges = await self._challenges(url, body, send)
                outcome = await self._close(current, url, send, challenges)
                await delete_channel(self.store, key)  # no-op when pympp already dropped it on signing the close
                self._forget(key, current.channel_id)
                self.closes.append(outcome)
                done.append(outcome)
                print(
                    f"session channel {outcome.channel_id} spent ({outcome.cumulative} of {outcome.deposit} authorized): "
                    f"{'closed cooperatively' if outcome.closed else 'dropped without a confirmed close'} ({outcome.detail}); "
                    "the next call opens a new channel",
                    flush=True,
                )
        return done

    def _forget(self, key: str, channel_id: str) -> None:
        with self._lock:
            entry = self._open.get(key)
            if entry is not None and entry.channel_id.lower() == channel_id.lower():
                del self._open[key]
            self._stuck.pop(channel_id, None)

    async def _challenges(self, url: str, body: dict[str, Any], send: Callable[[Any], Any]) -> list[Any]:
        import httpx
        from mpp.methods.tempo.session.client._session import session_challenges

        try:
            response = await asyncio.wait_for(send(httpx.Request("POST", url, json=body)), 30)
        except Exception:  # noqa: BLE001 - no challenge: the channel is dropped without a close
            return []
        return [c for c in session_challenges(response) if self.method.can_handle_challenge(c)]

    async def _close(self, entry: Any, url: str, send: Callable[[Any], Any], challenges: list[Any]) -> ChannelClose:
        from mpp.methods.tempo.session.client import SessionContext
        from mpp.methods.tempo.session.client._session import post_management_credential, read_receipt

        def outcome(closed: bool, detail: str) -> ChannelClose:
            return ChannelClose(entry.channel_id, entry.cumulative_amount, entry.deposit, closed, detail)

        descriptor = entry.descriptor
        matching = [
            c for c in challenges
            if str(c.request.get("recipient", "")).lower() == descriptor.payee.lower()
            and str(c.request.get("currency", "")).lower() == descriptor.token.lower()
        ]  # fmt: skip
        if not matching:
            return outcome(False, "the service offered no session challenge for this channel")
        context = SessionContext(
            action="close", channel_id=entry.channel_id, descriptor=descriptor,
            cumulative_amount_raw=str(entry.cumulative_amount),
        )  # fmt: skip

        async def create(challenge: Any, _: Any) -> str:
            return await self.method.create_session_credential(challenge, context, origin=self.origin)

        try:
            response = await post_management_credential(
                challenge=matching[0], context=SessionContext(action="close"), create_session_credential=create,
                send=send, url=url,
            )  # fmt: skip
        except Exception as error:  # noqa: BLE001 - whatever failed, the channel is not used again
            return outcome(False, f"close failed: {type(error).__name__}")
        if not response.is_success:
            return outcome(False, f"close answered {response.status_code}")
        receipt = read_receipt(response)
        if receipt is not None and receipt.channel_id.lower() != entry.channel_id.lower():
            return outcome(False, "close receipt names another channel")
        reference = getattr(receipt, "tx_hash", None) if receipt is not None else None
        return outcome(True, f"close transaction {reference}" if reference else f"close answered {response.status_code}")


def tempo_session(
    service: UpstreamService,
    limits: SpendLimits,
    *,
    key_env: str = "TEMPO_PRIVATE_KEY",
    expected_recipients: Sequence[str] | None = None,
    channel_store: str | Path | None = None,
) -> SessionChannels:
    """The session payment method for `service` and the tracker of its channels, signing with the key
    named by `key_env` (read by pympp, never here). Pass `.client_method` as the method of an `MppAccess`
    and the result as its `channels`, so that a spent channel is closed and replaced while it runs.

    The channel is pinned to the service's origin and currencies; `channel_store` names a file that
    keeps the open channel across restarts (`FileChannelKv`); without it the channel is remembered in
    memory only, and a restart opens a new one."""
    if service.chain_id not in (TEMPO_MAINNET, TEMPO_TESTNET):
        raise ValueError("refusing to start: upstream payments are only made on Tempo")
    if service.intent != "session":
        raise ValueError("tempo_session is for the session intent")
    from mpp.methods.tempo import TempoAccount

    account = TempoAccount.from_env(key_env)
    kv = FileChannelKv(channel_store) if channel_store else None
    return SessionChannels(
        account=account, service=service, limits=limits, expected_recipients=expected_recipients, kv=kv
    )


def tempo_methods(
    service: UpstreamService,
    limits: SpendLimits,
    *,
    key_env: str = "TEMPO_PRIVATE_KEY",
    root_account: str | None = None,
    expected_recipients: Sequence[str] | None = None,
) -> list[Any]:
    """pympp client methods for the charge intent of `service`, signing with the key named by the
    environment variable `key_env` (read by pympp; never read, returned or logged here). `root_account`
    is the wallet address when the key is a Tempo access key. Refuses a chain other than Tempo mainnet
    or testnet. The session intent needs `tempo_session`, whose channels `MppAccess` must also be given.
    """
    if service.chain_id not in (TEMPO_MAINNET, TEMPO_TESTNET):
        raise ValueError("refusing to start: upstream payments are only made on Tempo")
    if service.intent != "charge":
        raise ValueError("tempo_methods is for the charge intent; use tempo_session for session")
    from mpp.methods.tempo import TempoAccount
    from mpp.methods.tempo import client as tempo

    account = TempoAccount.from_env(key_env)
    return [
        tempo.charge(
            account=account,
            root_account=root_account,
            currencies=list(service.currencies),
            max_atomic_amount=limits.per_call_max,
            allowed_chain_ids=[service.chain_id],
            expected_recipients=list(expected_recipients) if expected_recipients else None,
        )
    ]
