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

The payer's key never appears here: the caller passes pympp client methods already bound to an
account (`tempo_methods` builds them from an environment variable name), and nothing in this module
logs or stores a key.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .provider_server import ANSWER_SYSTEM_PROMPT, ModelFailure, ModelReply, read_answer

TEMPO_MAINNET = 4217
TEMPO_TESTNET = 42431
OUSD = "0x20c0000000000000000000006a37da5c996874be"
USDC_E = "0x20c000000000000000000000b9537d11c60e8b50"
NANO_PER_UNIT = 1_000  # 6-decimal dollar tokens
INTENTS = ("charge", "session")


class SpendRefused(Exception):
    """A payment was not made because it would break a limit."""


@dataclass(frozen=True)
class SpendLimits:
    """All in the token's base units (6 decimals: 1_000_000 is one dollar). All required."""

    daily_cap: int
    per_call_max: int
    session_deposit_cap: int

    def __post_init__(self) -> None:
        for name in ("daily_cap", "per_call_max", "session_deposit_cap"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"refusing to start: {name} must be a positive integer of base units")
        if self.per_call_max > self.daily_cap or self.session_deposit_cap > self.daily_cap:
            raise ValueError("refusing to start: per_call_max and session_deposit_cap must not exceed daily_cap")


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
        self.total = 0
        self._refusals: dict[str, tuple[int, float]] = {}  # service -> consecutive refusals, time of the last

    def _roll(self) -> None:
        day = int(self._clock()) // 86_400
        if day != self._day:
            self._day, self._spent = day, 0

    def reserve(self, amount: int) -> None:
        """Counts `amount` as spent, or raises. Called before a credential is created."""
        with self._lock:
            self._roll()
            if amount <= 0:
                raise SpendRefused("a payment must have a positive amount")
            if amount > self.limits.per_call_max:
                raise SpendRefused(f"{amount} is over the per-call maximum {self.limits.per_call_max}")
            if self._spent + amount > self.limits.daily_cap:
                raise SpendRefused(f"{amount} would take today's spend over the daily cap {self.limits.daily_cap}")
            self._spent += amount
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

    @property
    def spent_today(self) -> int:
        with self._lock:
            self._roll()
            return self._spent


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

    def __post_init__(self) -> None:
        if self.intent not in INTENTS:
            raise ValueError(f"intent must be one of {INTENTS}")
        if self.shape not in ("openai", "anthropic"):
            raise ValueError("shape must be 'openai' or 'anthropic'")
        if not self.url.startswith("https://") and not self.url.startswith("http://127.0.0.1"):
            raise ValueError("an upstream service must be https")

    def body(self, prompt: str) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens}
        messages = [{"role": "user", "content": prompt}]
        if self.system and self.shape == "anthropic":
            body["system"] = self.system
        elif self.system:
            messages.insert(0, {"role": "system", "content": self.system})
        return body | {"messages": messages}

    def text_of(self, data: Any) -> str | None:
        try:
            if self.shape == "anthropic":
                text = "".join(part["text"] for part in data["content"] if part.get("type") == "text")
            else:
                text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return None
        if not isinstance(text, str):
            return None
        return read_answer(text, bool(self.system)) or None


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
    """`ModelAccess` over one `UpstreamService`. Calls are serialized: one payment at a time."""

    def __init__(
        self,
        service: UpstreamService,
        methods: Sequence[Any],
        ledger: SpendLedger,
        *,
        inner: Any = None,
        timeout: float = 120.0,
    ) -> None:
        if not isinstance(ledger, SpendLedger):
            raise ValueError("refusing to start: MppAccess needs a SpendLedger with all three limits")  # noqa: TRY004
        if not methods:
            raise ValueError("refusing to start: no payment method")
        from urllib.parse import urlsplit

        from mpp.client import PaymentTransport

        self.service = service
        self.ledger = ledger
        self._timeout = timeout
        self._refusal: SpendRefused | None = None
        self._selected: tuple[int, str, str] | None = None  # amount, currency, recipient of the offer being paid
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
                self.ledger.reserve(amount)
            except SpendRefused as error:
                refusal = error
                continue
            except (KeyError, TypeError, ValueError):
                continue
            self._selected = (amount, currency, str(request.get("recipient", "")))
            return [candidate]
        self._refusal = refusal
        return []

    async def _fetch(self, body: dict[str, Any]) -> Any:
        import httpx

        async with httpx.AsyncClient(transport=self._transport) as client:
            return await client.post(self.service.url, json=body, timeout=self._timeout)

    def answer(self, prompt: str, task_class: str) -> ModelReply:
        with self._call_lock:
            self._selected = None
            self._refusal = None
            name = self.service.service
            try:
                self.ledger.admit(name)  # an open breaker: not even the unpaid request is made
            except SpendRefused as error:
                raise ModelFailure(f"upstream not paid: {error}") from None
            try:
                future = asyncio.run_coroutine_threadsafe(self._fetch(self.service.body(prompt)), self._loop)
                response = future.result(self._timeout + 60)
            except Exception as error:  # noqa: BLE001 - whatever went wrong, the question is what was paid
                selected = self._selected
                if selected is None:
                    self.ledger.abandoned(name)
                    reason = str(self._refusal) if self._refusal else type(error).__name__
                    raise ModelFailure(f"upstream not paid: {reason}") from None
                # A credential may have been sent: the outcome is unknown, so the amount stays counted.
                self.ledger.refused(name)
                unknown = self._record(selected, "", False)
                raise ModelFailure(
                    f"upstream failed after payment: {type(error).__name__}", selected[0] * NANO_PER_UNIT, unknown.as_upstream()
                ) from None
            selected = self._selected
            if selected is None:
                self.ledger.abandoned(name)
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
                self.ledger.refused(name)
                raise ModelFailure(f"upstream answered {response.status_code} after payment", cost_nano, payment.as_upstream())
            try:
                text = self.service.text_of(response.json())
            except ValueError:
                text = None
            if text is None:
                self.ledger.refused(name)  # paid, and nothing usable came back: the same as any other refusal
                raise ModelFailure("upstream returned no text", cost_nano, payment.as_upstream())
            self.ledger.delivered(name)  # only now: an answer was extracted
            return ModelReply(text, cost_nano, payment.as_upstream())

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

    def retire_spent(self, cumulative_limit: int, headroom: int) -> list[str]:
        """Forgets every channel whose vouchers already authorize more than `cumulative_limit - headroom`:
        pympp refuses a voucher past `max_deposit`, so such a channel cannot pay for another call, and
        reusing it after a restart would fail every call. At most `headroom` of its deposit is left
        unauthorized; that part comes back when the channel is closed. Returns the channel ids forgotten.
        Call it before the store is in use."""
        retired = []
        with self._lock:
            data = self._read()
            for key, value in list(data.items()):
                try:
                    entry = json.loads(value)
                    spent = int(entry["cumulativeAmount"])
                except (ValueError, KeyError, TypeError):
                    continue
                if spent + headroom > cumulative_limit:
                    retired.append(str(entry.get("channelId", key)))
                    del data[key]
            if retired:
                self._write(data)
        return retired


def tempo_methods(
    service: UpstreamService,
    limits: SpendLimits,
    *,
    key_env: str = "TEMPO_PRIVATE_KEY",
    root_account: str | None = None,
    expected_recipients: Sequence[str] | None = None,
    channel_store: str | Path | None = None,
) -> list[Any]:
    """pympp client methods for `service`, signing with the key named by the environment variable
    `key_env` (read by pympp; never read, returned or logged here). `root_account` is the wallet
    address when the key is a Tempo access key. Refuses a chain other than Tempo mainnet or testnet.

    For the session intent the channel is pinned to the service's origin and currencies, and
    `channel_store` names a file that keeps the open channel across restarts (`FileChannelKv`);
    without it the channel is remembered in memory only, and a restart opens a new one.
    """
    if service.chain_id not in (TEMPO_MAINNET, TEMPO_TESTNET):
        raise ValueError("refusing to start: upstream payments are only made on Tempo")
    from mpp.methods.tempo import TempoAccount
    from mpp.methods.tempo import client as tempo

    account = TempoAccount.from_env(key_env)
    if service.intent == "charge":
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
    from decimal import Decimal
    from urllib.parse import urlsplit

    from mpp.methods.tempo.session.client import create_json_channel_store, session

    # max_deposit caps both the channel's deposit and the cumulative amount its vouchers authorize.
    deposit = str(Decimal(limits.session_deposit_cap) / Decimal(10**6))
    parts = urlsplit(service.url)
    store = None
    if channel_store:
        kv = FileChannelKv(channel_store)
        for channel in kv.retire_spent(limits.session_deposit_cap, limits.per_call_max):
            print(f"session channel {channel} is spent up to session_deposit_cap; a new one will be opened", flush=True)
        store = create_json_channel_store(kv)
    method = session(
        account=account, max_deposit=deposit, allowed_chain_ids=[service.chain_id],
        currencies=list(service.currencies), origin=f"{parts.scheme}://{parts.netloc}",
        expected_recipients=list(expected_recipients) if expected_recipients else None, channel_store=store,
    )  # fmt: skip
    return [method]
