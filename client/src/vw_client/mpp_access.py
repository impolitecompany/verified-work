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
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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

    def __init__(self, limits: SpendLimits, clock: Callable[[], float] = time.time) -> None:
        self.limits = limits
        self._clock = clock
        self._lock = threading.Lock()
        self._day = -1
        self._spent = 0
        self.total = 0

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

    def release(self, amount: int) -> None:
        """Gives back a reservation for a payment that certainly was not made."""
        with self._lock:
            self._roll()
            self._spent = max(0, self._spent - amount)
            self.total = max(0, self.total - amount)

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
            try:
                future = asyncio.run_coroutine_threadsafe(self._fetch(self.service.body(prompt)), self._loop)
                response = future.result(self._timeout + 60)
            except Exception as error:  # noqa: BLE001 - whatever went wrong, the question is what was paid
                selected = self._selected
                if selected is None:
                    reason = str(self._refusal) if self._refusal else type(error).__name__
                    raise ModelFailure(f"upstream not paid: {reason}") from None
                # A credential may have been sent: the outcome is unknown, so the amount stays counted.
                unknown = self._record(selected, "", False)
                raise ModelFailure(
                    f"upstream failed after payment: {type(error).__name__}", selected[0] * NANO_PER_UNIT, unknown.as_upstream()
                ) from None
            selected = self._selected
            if selected is None:
                reason = str(self._refusal) if self._refusal else f"status {response.status_code}, no payable offer"
                raise ModelFailure(f"upstream not paid: {reason}")
            receipt = _receipt_fields(response.headers.get("payment-receipt"))
            confirmed = receipt.get("status") == "success"
            if response.status_code == 402 and not confirmed:
                # The service refused the credential: nothing was delivered and, for a charge, the
                # transfer was not accepted. Count it as not spent.
                self.ledger.release(selected[0])
                raise ModelFailure("upstream refused the payment")
            payment = self._record(selected, str(receipt.get("reference", "")), confirmed)
            cost_nano = payment.amount * NANO_PER_UNIT
            if response.status_code >= 400:
                raise ModelFailure(f"upstream answered {response.status_code} after payment", cost_nano, payment.as_upstream())
            try:
                text = self.service.text_of(response.json())
            except ValueError:
                text = None
            if text is None:
                raise ModelFailure("upstream returned no text", cost_nano, payment.as_upstream())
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


def tempo_methods(
    service: UpstreamService,
    limits: SpendLimits,
    *,
    key_env: str = "TEMPO_PRIVATE_KEY",
    root_account: str | None = None,
    expected_recipients: Sequence[str] | None = None,
) -> list[Any]:
    """pympp client methods for `service`, signing with the key named by the environment variable
    `key_env` (read by pympp; never read, returned or logged here). `root_account` is the wallet
    address when the key is a Tempo access key. Refuses a chain other than Tempo mainnet or testnet.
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

    from mpp.methods.tempo.session.client import session

    deposit = str(Decimal(limits.session_deposit_cap) / Decimal(10**6))
    return [session(account=account, max_deposit=deposit, allowed_chain_ids=[service.chain_id])]
