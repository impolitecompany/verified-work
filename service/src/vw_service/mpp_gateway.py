"""Payment by a stock MPP client: a `402` with a standard `WWW-Authenticate: Payment` challenge, then the
same request again with `Authorization: Payment <credential>`.

The protocol work is pympp's (`mpp.server.Mpp` with the Tempo `charge` intent): it writes the challenge,
binds it to this request (method, route, path and the SHA-256 digest of the body), and verifies the
credential, which includes reading the payer's transfer from the chain. Only `push` is offered: the payer
broadcasts its own transfer and sends the transaction hash, so this service sends nothing to the chain. It
makes three read-only RPC calls per payment (`eth_chainId`, `eth_getTransactionReceipt`,
`eth_getTransactionByHash`).

What this module adds:

- The price is honoured for the life of the challenge. A request that comes back with a credential is
  verified against the amount its own challenge named, not against the current price. That is safe because
  pympp accepts only a challenge it signed itself (the challenge id is an HMAC over the amount, the
  recipient, the expiry and the body digest), and only before it expires.
- One purchase per credential. pympp refuses a transaction hash it has already accepted (the hashes are
  kept in the service's database, table `mpp_replay`), and `PaymentLedger.claim` inserts the hash under a
  primary key before any work starts, so two requests carrying one credential cannot both run.
- Refunds owed. The service cannot send a transaction, so when a purchase is paid and not delivered the
  ledger records a refund as owed to the paying account. It is shown to the payer (`GET /v1/payments/{id}`,
  the answer's receipt, the benchmark's status) and to the operator (`admin list-mpp-payments`), who sends it
  by hand and records it (`admin mark-refund-paid`).

Nothing here holds or reads a wallet key.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

import anyio
import anyio.to_thread
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .answer_jobs import STALE_SECONDS as JOB_STALE_SECONDS
from .config import ConfigError, MppSettings
from .db import Database
from .errors import ApiError
from .logs import log

logger = logging.getLogger("vw_service")

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS mpp_payments (
    reference TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL UNIQUE,
    challenge_id TEXT NOT NULL,
    product TEXT NOT NULL,
    payer TEXT NOT NULL,
    amount BIGINT NOT NULL,
    currency TEXT NOT NULL,
    chain_id BIGINT NOT NULL,
    status TEXT NOT NULL,
    receipt_id TEXT,
    refund_amount BIGINT NOT NULL DEFAULT 0,
    refund_reason TEXT,
    refund_reference TEXT,
    created_at BIGINT NOT NULL,
    finished_at BIGINT
)
""",
    """
CREATE TABLE IF NOT EXISTS mpp_replay (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    expires_at BIGINT
)
""",
)
PRODUCTS = ("answer", "benchmark")
STALE_RUNNING_SECONDS = 900  # a purchase still `running` after this was cut off (a restart, a crash)
INTERRUPTED_REASON = "the purchase was interrupted before it was delivered"
REFUND_HOW = (
    "This service cannot send a transaction, so a refund is not automatic: it is recorded as owed to the paying "
    "account and the operator sends it by hand. This record shows when it has been sent."
)


@dataclass(frozen=True)
class PaymentRow:
    reference: str  # the hash of the payer's transfer
    payment_id: str
    challenge_id: str
    product: str
    payer: str
    amount: int
    currency: str
    chain_id: int
    status: str  # running | delivered | refund_owed | refunded
    receipt_id: str | None
    refund_amount: int
    refund_reason: str | None
    refund_reference: str | None
    created_at: int
    finished_at: int | None

    def public(self) -> dict[str, Any]:
        """What the payer may see. No request content is ever in a payment record."""
        refund = None
        if self.status in ("refund_owed", "refunded"):
            refund = {
                "status": "owed" if self.status == "refund_owed" else "sent",
                "amount": str(self.refund_amount),
                "to": self.payer,
                "reason": self.refund_reason,
                "reference": self.refund_reference,
                "how": REFUND_HOW,
            }
        return {
            "payment_id": self.payment_id,
            "status": self.status,
            "product": self.product,
            "method": "tempo",
            "intent": "charge",
            "amount": str(self.amount),
            "currency": self.currency,
            "chain_id": self.chain_id,
            "payer": self.payer,
            "reference": self.reference,
            "receipt_id": self.receipt_id,
            "paid_at": self.created_at,
            "refund": refund,
            "status_url": f"/v1/payments/{self.payment_id}",
        }


_COLUMNS = (
    "reference, payment_id, challenge_id, product, payer, amount, currency, chain_id, status, receipt_id,"
    " refund_amount, refund_reason, refund_reference, created_at, finished_at"
)


def _row(row: Any) -> PaymentRow:
    return PaymentRow(
        str(row[0]), str(row[1]), str(row[2]), str(row[3]), str(row[4]), int(row[5]), str(row[6]), int(row[7]),
        str(row[8]), None if row[9] is None else str(row[9]), int(row[10]), None if row[11] is None else str(row[11]),
        None if row[12] is None else str(row[12]), int(row[13]), None if row[14] is None else int(row[14]),
    )  # fmt: skip


class PaymentLedger:
    """Every MPP payment the service accepted, what it bought, and what is owed back."""

    def __init__(self, database: Database, clock: Callable[[], int]) -> None:
        self._db, self._now = database, clock
        with self._db.begin(True) as con:
            for statement in SCHEMA:
                con.execute(statement)

    def claim(
        self, *, reference: str, challenge_id: str, product: str, payer: str, amount: int, currency: str, chain_id: int
    ) -> PaymentRow | None:
        """Takes the payment for one purchase, or returns None when this transfer already bought one."""
        if product not in PRODUCTS:
            raise ValueError(f"product must be one of {PRODUCTS}")
        payment_id = "pay_" + secrets.token_urlsafe(16)
        with self._db.begin(True) as con:
            done = con.execute(
                "INSERT INTO mpp_payments (reference, payment_id, challenge_id, product, payer, amount, currency, chain_id,"
                " status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?) ON CONFLICT (reference) DO NOTHING",
                (reference, payment_id, challenge_id, product, payer, amount, currency, chain_id, self._now()),
            )
            if int(done.rowcount) != 1:
                return None
        return self.get(payment_id)

    def deliver(self, payment_id: str, receipt_id: str) -> PaymentRow:
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE mpp_payments SET status = 'delivered', receipt_id = ?, finished_at = ? WHERE payment_id = ? AND status = 'running'",
                (receipt_id, self._now(), payment_id),
            )
        return self._must(payment_id)

    def owe_refund(self, payment_id: str, reason: str, receipt_id: str | None = None) -> PaymentRow:
        """The whole amount is owed back. A refund already sent stays sent."""
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE mpp_payments SET status = 'refund_owed', refund_amount = amount, refund_reason = ?,"
                " receipt_id = COALESCE(?, receipt_id), finished_at = COALESCE(finished_at, ?)"
                " WHERE payment_id = ? AND status IN ('running', 'delivered')",
                (reason, receipt_id, self._now(), payment_id),
            )
        return self._must(payment_id)

    def owe_refund_for(self, receipt_id: str, reason: str) -> PaymentRow | None:
        """For work that fails after it was accepted (a benchmark run): by what the payment bought."""
        row = self.by_receipt(receipt_id)
        return None if row is None else self.owe_refund(row.payment_id, reason)

    def mark_refunded(self, payment_id: str, refund_reference: str) -> bool:
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE mpp_payments SET status = 'refunded', refund_reference = ? WHERE payment_id = ? AND status = 'refund_owed'",
                (refund_reference, payment_id),
            )
            return int(done.rowcount) == 1

    def reconcile(self) -> int:
        """Finds what was paid and can no longer be delivered: a purchase cut off while it ran, and a paid
        benchmark whose run failed. Each becomes a refund owed. Returns how many it found. Runs at start and
        on the answer jobs' timer (answer_jobs.py), so it is safe on a live service with several processes:

        - A purchase whose answer job is known dead is refunded at once: the job was marked failed by a sweep
          (its process stopped), or it is still `running` with a heartbeat older than the one the sweep uses.
          A job in a live process renews its heartbeat, so its payment is left alone.
        - Any other purchase still `running` (a benchmark between payment and acceptance, an answer whose job
          was never stored or that predates the link) only after `STALE_RUNNING_SECONDS`, as before.

        A delivery that comes after the refund was recorded changes nothing: `deliver` acts only on a
        `running` payment."""
        found = 0
        now = self._now()
        jobs = self._has_table("answer_jobs")
        with self._db.begin(True) as con:
            if jobs:
                found += int(
                    con.execute(
                        "UPDATE mpp_payments SET status = 'refund_owed', refund_amount = amount, finished_at = ?,"
                        " refund_reason = ? WHERE status = 'running' AND product = 'answer' AND payment_id IN"
                        " (SELECT payment_id FROM answer_jobs WHERE payment_id IS NOT NULL"
                        " AND (status = 'failed' OR (status = 'running' AND beat_at < ?)))",
                        (now, INTERRUPTED_REASON, now - JOB_STALE_SECONDS),
                    ).rowcount
                )
            found += int(
                con.execute(
                    "UPDATE mpp_payments SET status = 'refund_owed', refund_amount = amount, finished_at = ?,"
                    " refund_reason = ? WHERE status = 'running' AND created_at < ?",
                    (now, INTERRUPTED_REASON, now - STALE_RUNNING_SECONDS),
                ).rowcount
            )
            if self._has_table("benchmarks", con):
                found += int(
                    con.execute(
                        "UPDATE mpp_payments SET status = 'refund_owed', refund_amount = amount,"
                        " refund_reason = 'the benchmark run failed'"
                        " WHERE product = 'benchmark' AND status = 'delivered'"
                        " AND receipt_id IN (SELECT id FROM benchmarks WHERE status = 'failed')"
                    ).rowcount
                )
        return found

    def _has_table(self, table: str, con: Any = None) -> bool:
        query = (
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?"
            if self._db.kind == "postgres"
            else "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?"
        )
        if con is not None:
            return bool(int(con.execute(query, (table,)).fetchone()[0]))
        with self._db.begin(False) as own:
            return bool(int(own.execute(query, (table,)).fetchone()[0]))

    def get(self, payment_id: str) -> PaymentRow | None:
        return self._one("payment_id", payment_id)

    def by_receipt(self, receipt_id: str) -> PaymentRow | None:
        return self._one("receipt_id", receipt_id)

    def by_reference(self, reference: str) -> PaymentRow | None:
        return self._one("reference", reference)

    def _one(self, column: str, value: str) -> PaymentRow | None:
        with self._db.begin(False) as con:
            row = con.execute(f"SELECT {_COLUMNS} FROM mpp_payments WHERE {column} = ?", (value,)).fetchone()
        return None if row is None else _row(row)

    def _must(self, payment_id: str) -> PaymentRow:
        row = self.get(payment_id)
        assert row is not None
        return row

    def listing(self, refunds_only: bool = False) -> list[PaymentRow]:
        where = " WHERE status IN ('refund_owed', 'refunded')" if refunds_only else ""
        with self._db.begin(False) as con:
            rows = con.execute(f"SELECT {_COLUMNS} FROM mpp_payments{where} ORDER BY created_at, payment_id").fetchall()
        return [_row(row) for row in rows]

    def totals(self) -> dict[str, Any]:
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT product, status, COUNT(*), COALESCE(SUM(amount), 0) FROM mpp_payments GROUP BY product, status"
            ).fetchall()
        out: dict[str, Any] = {product: {} for product in PRODUCTS}
        for product, status, count, amount in rows:
            out.setdefault(str(product), {})[str(status)] = {"payments": int(count), "amount": str(int(amount))}
        return out


class ReplayStore:
    """pympp's key-value store (`mpp.store.Store`) on the service's database, so that a transaction hash
    accepted once stays refused after a restart and on every instance that shares the database."""

    def __init__(self, database: Database, clock: Callable[[], float]) -> None:
        self._db, self._now = database, clock

    def _get(self, key: str) -> Any | None:
        with self._db.begin(False) as con:
            row = con.execute("SELECT value, expires_at FROM mpp_replay WHERE key = ?", (key,)).fetchone()
        if row is None or (row[1] is not None and int(row[1]) <= self._now()):
            return None
        return json.loads(str(row[0]))

    def _put(self, key: str, value: Any, expires_at: float | None, only_if_absent: bool) -> bool:
        expires = None if expires_at is None else math.ceil(expires_at)
        with self._db.begin(True) as con:
            con.execute("DELETE FROM mpp_replay WHERE key = ? AND expires_at IS NOT NULL AND expires_at <= ?", (key, int(self._now())))
            action = "NOTHING" if only_if_absent else "UPDATE SET value = excluded.value, expires_at = excluded.expires_at"
            done = con.execute(
                f"INSERT INTO mpp_replay (key, value, expires_at) VALUES (?, ?, ?) ON CONFLICT (key) DO {action}",
                (key, json.dumps(value), expires),
            )
            return int(done.rowcount) == 1

    def _delete(self, key: str) -> None:
        with self._db.begin(True) as con:
            con.execute("DELETE FROM mpp_replay WHERE key = ?", (key,))

    async def get(self, key: str) -> Any | None:
        return await anyio.to_thread.run_sync(self._get, key)

    async def put(self, key: str, value: Any) -> None:
        await anyio.to_thread.run_sync(self._put, key, value, None, False)

    async def put_until(self, key: str, value: Any, expires_at: float) -> None:
        await anyio.to_thread.run_sync(self._put, key, value, expires_at, False)

    async def delete(self, key: str) -> None:
        await anyio.to_thread.run_sync(self._delete, key)

    async def put_if_absent(self, key: str, value: Any) -> bool:
        return await anyio.to_thread.run_sync(self._put, key, value, None, True)

    async def put_if_absent_until(self, key: str, value: Any, expires_at: float) -> bool:
        return await anyio.to_thread.run_sync(self._put, key, value, expires_at, True)


@dataclass
class Paid:
    """A verified payment that has been claimed for one purchase. The route must end it with
    `MppGateway.deliver` or `MppGateway.owe_refund`."""

    row: PaymentRow
    _result: Any  # pympp's PaymentVerified: it writes the Payment-Receipt header

    @property
    def payment_id(self) -> str:
        return self.row.payment_id

    @property
    def payer(self) -> str:
        return self.row.payer

    def receipt(self, response: Response) -> Response:
        """Adds pympp's `Payment-Receipt` header (and `Cache-Control: private`) to the response."""
        out: Response = self._result.with_receipt(response)
        return out


def amount_from_credential(authorization: str | None) -> int | None:
    """The amount named by the challenge a credential answers, or None when there is no readable credential.
    Nothing is trusted on this reading alone: pympp then checks that this service signed that challenge."""
    if not authorization or authorization.split(" ", 1)[0].lower() != "payment":
        return None
    try:
        from mpp import Credential

        echoed = Credential.from_authorization(authorization).challenge.request
        if isinstance(echoed, str):
            echoed = json.loads(base64.urlsafe_b64decode(echoed + "=" * (-len(echoed) % 4)))
        amount = int(str(echoed["amount"]))
    except Exception:  # noqa: BLE001 - an unreadable credential is pympp's to refuse
        return None
    return amount if amount > 0 else None


class MppGateway:
    def __init__(
        self,
        settings: MppSettings,
        database: Database,
        clock: Callable[[], int],
        *,
        secret_key: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """`http_client` is the client for the RPC node (tests pass one that talks to a fake node)."""
        from mpp.methods.tempo import server as tempo
        from mpp.server import Mpp

        if not settings.enabled:
            raise ConfigError("MPP payment is not configured (VW_MPP_RECIPIENT)")
        self.settings = settings
        self.ledger = PaymentLedger(database, clock)
        replay = ReplayStore(database, clock)
        methods = tempo.charge(
            recipient=settings.recipient, chain_id=settings.chain_id, rpc_url=settings.rpc_url,
            currencies=[settings.currency], decimals=settings.decimals, store=replay, http_client=http_client,
            # Push only: the payer broadcasts its own transfer. With "pull" this service would be the one to
            # broadcast the payer's signed transaction, and it sends nothing to the chain.
            supported_modes=["push"],
        )  # fmt: skip
        self._mpp = Mpp(methods=methods, realm=settings.realm, secret_key=secret_key, store=replay)

    @classmethod
    def from_env(
        cls, settings: MppSettings, database: Database, clock: Callable[[], int], env: Mapping[str, str]
    ) -> MppGateway | None:
        """None when MPP payment is off. Refuses to start with the payment on and no key to sign challenges."""
        if not settings.enabled:
            return None
        secret = env.get(settings.signing_key_env, "").strip()
        if len(secret) < 32:
            raise ConfigError(
                f"MPP payment refuses to start: {settings.signing_key_env} must hold the key that signs payment "
                "challenges, at least 32 characters (openssl rand -hex 32)"
            )
        return cls(settings, database, clock, secret_key=secret)

    # ---- the offer ------------------------------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        s = self.settings
        return {
            "method": "tempo", "intent": "charge", "modes": ["push"], "currency": s.currency, "decimals": s.decimals,
            "recipient": s.recipient, "chain_id": s.chain_id, "realm": s.realm,
            "challenge_seconds": s.challenge_seconds,
            "price_rule": "the price in a challenge holds until the challenge expires",
            "refunds": REFUND_HOW,
        }  # fmt: skip

    def offer(self, amount: int | None, description: str) -> dict[str, Any]:
        """One `x-payment-info` offer for the discovery document. `amount` None: the price varies by request."""
        return {
            "method": "tempo", "intent": "charge", "currency": self.settings.currency,
            "amount": None if amount is None else str(amount), "description": description,
        }  # fmt: skip

    # ---- one purchase ---------------------------------------------------------------------------

    def charge(self, request: Request, *, product: str, price: Callable[[], int], description: str) -> Paid | Response:
        """Call from a route that runs in a worker thread (a plain `def` route), after the request has been
        validated. Returns the response to send as it is (the 402 challenge, or a refusal), or the payment,
        verified on-chain and claimed for this one purchase."""
        echoed = amount_from_credential(request.headers.get("authorization"))
        # A request that answers a challenge is held to the price that challenge named (see the module text).
        amount = echoed if echoed is not None else price()
        if amount <= 0:
            raise ApiError(503, "price_unavailable", "this purchase has no price at the moment")
        try:
            result = anyio.from_thread.run(self._verify, request, amount, description, True)
        except Exception as error:  # noqa: BLE001 - pympp raises when the node cannot settle the question either way
            # The node does not know the transaction (yet), or did not answer. Nothing was claimed and no job ran.
            log(logger, "mpp_unverifiable", product=product, error_type=type(error).__name__)
            raise ApiError(
                503, "payment_unverifiable",
                "the payment could not be checked on the chain: the node does not know the transaction, or did not "
                "answer. Nothing was run. If the transfer was made, send the same request and credential again shortly",
                retry_after=5,
            ) from None  # fmt: skip
        if result.status != 200 or getattr(result, "credential", None) is None:
            refused = result.challenge
            if echoed is not None and refused.status == 402:
                # The refusal carries a new challenge, and pympp wrote it for the amount this request was
                # verified against, which the sender chose. A challenge is only ever issued at the current
                # price: write it again without the credential.
                current = price()
                if current <= 0:
                    raise ApiError(503, "price_unavailable", "this purchase has no price at the moment")
                if current != amount:
                    fresh = anyio.from_thread.run(self._verify, request, current, description, False)
                    return self._challenge(fresh.challenge, product, current, _detail(refused))
                amount = current
            return self._challenge(refused, product, amount)
        receipt, credential = result.receipt, result.credential
        reference = str(receipt.reference).lower()
        payer = str(receipt.payer or "").lower() or str(credential.source or "").rsplit(":", 1)[-1].lower()
        row = self.ledger.claim(
            reference=reference, challenge_id=str(credential.challenge.id), product=product, payer=payer,
            amount=amount, currency=self.settings.currency, chain_id=self.settings.chain_id,
        )  # fmt: skip
        if row is None:
            used = self.ledger.by_reference(reference)
            raise ApiError(
                409, "credential_already_used",
                "this payment has already bought one purchase and buys no second one; send the request without a "
                "credential to get a new challenge",
                payment_id=used.payment_id if used else None, status_url=f"/v1/payments/{used.payment_id}" if used else None,
            )  # fmt: skip
        log(
            logger, "mpp_payment", payment_id=row.payment_id, product=product, amount=amount, payer=payer,
            reference=reference,
        )  # fmt: skip
        return Paid(row, result)

    async def _verify(self, request: Request, amount: int, description: str, with_credential: bool) -> Any:
        from mpp.server import Request as PaymentRequest
        from mpp.server.decorator import to_request

        handler = self._mpp.charge(
            amount=format(Decimal(amount).scaleb(-self.settings.decimals), "f"), digest=True,
            expires_in=timedelta(seconds=self.settings.challenge_seconds), description=description,
        )  # fmt: skip
        incoming = await to_request(request)
        if not with_credential:
            headers = [(name, value) for name, value in incoming.headers.multi_items() if name.lower() != "authorization"]
            incoming = PaymentRequest(incoming.method, incoming.url, headers, incoming.body, incoming.route)
        return await handler(incoming)

    def _challenge(self, challenge: Any, product: str, amount: int, refused_because: str | None = None) -> Response:
        """pympp's response (the 402 with its challenge, or a final refusal), with the terms repeated in the
        problem body for a reader who has no MPP client."""
        headers = [(name, value) for name, value in challenge.headers.multi_items() if name.lower() != "content-length"]
        body = challenge.body or b""
        if challenge.status == 402:
            try:
                problem = json.loads(body)
                if refused_because:
                    problem["refused"] = refused_because
                s = self.settings
                problem["offer"] = {
                    "product": product, "method": "tempo", "intent": "charge", "amount": str(amount),
                    "currency": s.currency, "decimals": s.decimals, "recipient": s.recipient, "chain_id": s.chain_id,
                    "valid_seconds": s.challenge_seconds, "discovery": "/openapi.json",
                }  # fmt: skip
                body = json.dumps(problem).encode()
            except ValueError:
                pass
        response = Response(content=body, status_code=challenge.status)
        del response.headers["content-length"]
        for name, value in headers:
            response.headers.append(name, value)
        response.headers["content-length"] = str(len(body))
        return response

    def deliver(self, paid: Paid, receipt_id: str) -> PaymentRow:
        paid.row = self.ledger.deliver(paid.payment_id, receipt_id)
        return paid.row

    def owe_refund(self, paid: Paid, reason: str, receipt_id: str | None = None) -> PaymentRow:
        paid.row = self.ledger.owe_refund(paid.payment_id, reason, receipt_id)
        log(
            logger, "mpp_refund_owed", payment_id=paid.payment_id, product=paid.row.product, amount=paid.row.refund_amount,
            payer=paid.row.payer, reason=reason,
        )  # fmt: skip
        return paid.row


def _detail(challenge: Any) -> str | None:
    try:
        detail = json.loads(challenge.body or b"{}").get("detail")
    except ValueError:
        return None
    return str(detail) if detail else None


def refund_notice(row: PaymentRow) -> str:
    return (
        f"Your payment of {row.amount} base units was taken and nothing was delivered. A refund of {row.refund_amount} "
        f"base units to {row.payer} is recorded as owed. It is not automatic: this service cannot send a transaction, "
        f"so the operator sends it by hand. GET /v1/payments/{row.payment_id} shows when it has been sent."
    )


def failed_after_payment(paid: Paid, row: PaymentRow, code: str, message: str, status: int = 502) -> Response:
    """The response when work that was paid for could not be done."""
    body = {"error": {"code": code, "message": f"{message} {refund_notice(row)}", "payment": row.public()}}
    return paid.receipt(JSONResponse(body, status_code=status))


def add_payment_routes(app: FastAPI, gateway: MppGateway | None, limit_ip: Callable[..., str]) -> None:
    from fastapi import Depends

    def get_payment(payment_id: str) -> dict[str, Any]:
        """One MPP payment: what it bought and whether a refund is owed or was sent. The id is the secret: it
        is given only to the payer, in the response to the paid request. No request content is in it."""
        row = gateway.ledger.get(payment_id) if gateway is not None else None
        if row is None:
            raise ApiError(404, "not_found", "no such payment")
        return row.public()

    app.get("/v1/payments/{payment_id}", dependencies=[Depends(limit_ip)])(get_payment)
