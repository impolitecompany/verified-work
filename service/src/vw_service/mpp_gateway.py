"""Payment by a stock MPP client: a `402` with a standard `WWW-Authenticate: Payment` challenge, then the
same request again with `Authorization: Payment <credential>`.

The protocol work is pympp's (`mpp.server.Mpp` with the Tempo `charge` intent): it writes the challenge,
binds it to this request (method, route, path and the SHA-256 digest of the body), and verifies the
credential, which includes reading the payer's transfer from the chain. Only `push` is offered: the payer
broadcasts its own transfer and sends the transaction hash, so verifying a payment sends nothing to the
chain. It makes three read-only RPC calls per payment (`eth_chainId`, `eth_getTransactionReceipt`,
`eth_getTransactionByHash`).

What this module adds:

- Market pricing with an escrow. A `charge` is one fixed amount paid before the job runs, so for an answer the
  challenge names the most the job can cost (every rung at the providers' current bids, the contract's fees
  and the settlement gas the flat fee does not cover). That amount is an escrow: the purchase keeps what the
  job actually cost (`settle`) and the rest is a refund. No margin is added and nothing below cost is kept.
- The escrow is honoured for the life of the challenge. A request that comes back with a credential is
  verified against the amount its own challenge named, not against the current price. That is safe because
  pympp accepts only a challenge it signed itself (the challenge id is an HMAC over the amount, the
  recipient, the expiry and the body digest), and only before it expires.
- One purchase per credential. pympp refuses a transaction hash it has already accepted (the hashes are
  kept in the service's database, table `mpp_payments` and `mpp_replay`), and `PaymentLedger.claim` inserts
  the hash under a primary key before any work starts, so two requests carrying one credential cannot both run.
- Refunds. What a purchase did not cost is recorded on its row (`refund_state` = `owed`). With
  `VW_MPP_AUTO_REFUND=1` the service sends it (mpp_refunds.py); otherwise the operator sends it by hand and
  records it (`admin mark-refund-paid`). Either way it is shown to the payer (`GET /v1/payments/{id}`, the
  answer's receipt, the benchmark's status) and to the operator (`admin list-mpp-payments`).

Nothing here holds or reads a wallet key.
"""

from __future__ import annotations

import base64
import dataclasses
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
from .db import Database, add_missing_columns
from .discovery import usd_price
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
# Added for market pricing; an older database gets them at start (db.add_missing_columns).
MIGRATIONS = (
    ("mpp_payments", "job_cost", "BIGINT"),  # what the purchase cost before any refund transfer; NULL while running
    ("mpp_payments", "cost_detail", "TEXT"),  # JSON: the contract's charge, what each provider got, fees, gas
    ("mpp_payments", "refund_due", "BIGINT NOT NULL DEFAULT 0"),  # amount - job_cost: what is owed back, gross
    ("mpp_payments", "refund_state", "TEXT"),  # NULL (nothing owed) | owed | sending | sent | kept
    ("mpp_payments", "refund_gas", "BIGINT NOT NULL DEFAULT 0"),  # the most the refund transfer can cost; kept
    ("mpp_payments", "refund_nonce", "BIGINT"),
    ("mpp_payments", "refund_raw", "TEXT"),  # the signed refund transfer, kept so it is only ever re-broadcast
    ("mpp_payments", "refund_attempts", "BIGINT NOT NULL DEFAULT 0"),
    ("mpp_payments", "refund_sent_at", "BIGINT"),
    ("mpp_payments", "refund_note", "TEXT"),
)
PRODUCTS = ("answer", "benchmark")
REFUND_STATES = ("owed", "sending", "sent", "kept")
MAX_REFUND_ATTEMPTS = 3  # a refund that failed this often is left for the operator
STALE_RUNNING_SECONDS = 900  # a purchase still `running` after this was cut off (a restart, a crash)
INTERRUPTED_REASON = "the purchase was interrupted before it was delivered"
NOT_USED_REASON = "the job cost less than the escrow"
REFUND_HOW_AUTO = (
    "Sent automatically from the address that received the payment, to the paying address, as one transfer of the "
    "same token, usually within a minute. The transfer's own network fee is taken from it. A refund smaller than "
    "that fee, or than the dust limit, is kept and shown here as kept."
)
REFUND_HOW_MANUAL = (
    "This service is not configured to send refunds itself: the refund is recorded as owed to the paying account and "
    "the operator sends it by hand. This record shows when it has been sent."
)


@dataclass(frozen=True)
class PaymentRow:
    reference: str  # the hash of the payer's transfer
    payment_id: str
    challenge_id: str
    product: str
    payer: str
    amount: int  # what the payer sent: the escrow
    currency: str
    chain_id: int
    status: str  # running | delivered | refund_owed (not delivered) | refunded (not delivered, refund sent)
    receipt_id: str | None
    refund_amount: int  # what is (or was) sent back: refund_due less the refund transfer's gas once it is sent
    refund_reason: str | None
    refund_reference: str | None  # the refund transfer's hash
    created_at: int
    finished_at: int | None
    job_cost: int | None = None
    cost_detail: str | None = None
    refund_due: int = 0
    refund_state: str | None = None
    refund_gas: int = 0
    refund_nonce: int | None = None
    refund_raw: str | None = None
    refund_attempts: int = 0
    refund_sent_at: int | None = None
    refund_note: str | None = None
    auto_refund: bool = False  # whether this service sends refunds itself (not stored: the ledger's setting)

    @property
    def kept(self) -> int | None:
        """What the service keeps of the payment, refund transfer's gas included. None while it is not known."""
        if self.job_cost is None:
            return None
        if self.refund_state in ("sending", "sent"):
            return self.amount - self.refund_amount
        if self.refund_state == "owed":
            return self.job_cost
        return self.amount  # nothing owed back, or a refund too small to send

    def public(self) -> dict[str, Any]:
        """What the payer may see. No request content is ever in a payment record."""
        refund = None
        if self.refund_state is not None:
            refund = {
                "status": self.refund_state,
                "amount": str(self.refund_amount if self.refund_state in ("sending", "sent") else self.refund_due),
                "owed_before_gas": str(self.refund_due),
                "gas": str(self.refund_gas),
                "to": self.payer,
                "reason": self.refund_reason,
                "reference": self.refund_reference if self.refund_state in ("sending", "sent") else None,
                "how": REFUND_HOW_AUTO if self.auto_refund else REFUND_HOW_MANUAL,
            }
            if self.refund_state == "kept":
                refund["note"] = self.refund_note
        cost = None
        if self.job_cost is not None:
            detail = json.loads(self.cost_detail) if self.cost_detail else {}
            cost = {"amount": str(self.job_cost), **detail, "refund_gas": str(self.refund_gas)}
        kept = self.kept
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
            "cost": cost,
            "kept": None if kept is None else str(kept),
            "refund": refund,
            "status_url": f"/v1/payments/{self.payment_id}",
        }


_COLUMNS = (
    "reference, payment_id, challenge_id, product, payer, amount, currency, chain_id, status, receipt_id,"
    " refund_amount, refund_reason, refund_reference, created_at, finished_at, job_cost, cost_detail, refund_due,"
    " refund_state, refund_gas, refund_nonce, refund_raw, refund_attempts, refund_sent_at, refund_note"
)


def _opt_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _row(row: Any) -> PaymentRow:
    return PaymentRow(
        str(row[0]), str(row[1]), str(row[2]), str(row[3]), str(row[4]), int(row[5]), str(row[6]), int(row[7]),
        str(row[8]), _opt_str(row[9]), int(row[10]), _opt_str(row[11]), _opt_str(row[12]), int(row[13]), _opt_int(row[14]),
        _opt_int(row[15]), _opt_str(row[16]), int(row[17]), _opt_str(row[18]), int(row[19]), _opt_int(row[20]),
        _opt_str(row[21]), int(row[22]), _opt_int(row[23]), _opt_str(row[24]),
    )  # fmt: skip


# A row's refund may be (re)written only while nothing is being or has been sent for it.
_REFUND_OPEN = "COALESCE(refund_state, '') NOT IN ('sending', 'sent')"
_FULL_REFUND = (
    "status = 'refund_owed', job_cost = 0, cost_detail = NULL, refund_due = amount, refund_amount = amount,"
    " refund_state = 'owed'"
)


class PaymentLedger:
    """Every MPP payment the service accepted, what it bought, what it cost, and what is owed back."""

    def __init__(self, database: Database, clock: Callable[[], int], min_refund: int = 0) -> None:
        self._db, self._now, self.min_refund = database, clock, min_refund
        self.auto_refund = False  # set when a refund sender runs (mpp_refunds.py)
        with self._db.begin(True) as con:
            for statement in SCHEMA:
                con.execute(statement)
        add_missing_columns(self._db, MIGRATIONS)
        with self._db.begin(True) as con:
            # Rows written before refunds had a state: a refund owed or sent by hand keeps its meaning.
            con.execute(
                "UPDATE mpp_payments SET refund_state = 'owed', refund_due = refund_amount, job_cost = 0"
                " WHERE status = 'refund_owed' AND refund_state IS NULL"
            )
            con.execute(
                "UPDATE mpp_payments SET refund_state = 'sent', refund_due = refund_amount, job_cost = 0"
                " WHERE status = 'refunded' AND refund_state IS NULL"
            )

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
        """Delivered at a fixed price (a benchmark): the whole amount is the cost, nothing is owed back."""
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE mpp_payments SET status = 'delivered', receipt_id = ?, finished_at = ?, job_cost = amount"
                " WHERE payment_id = ? AND status = 'running'",
                (receipt_id, self._now(), payment_id),
            )
        return self._must(payment_id)

    def settle(self, payment_id: str, receipt_id: str, cost: int, detail: Mapping[str, Any]) -> PaymentRow:
        """Delivered at market price: the purchase keeps `cost` and the rest of the escrow is owed back. A cost
        above the amount paid cannot happen (the job's budget is the escrow less the gas share); if it did, the
        whole amount is kept and nothing more is asked of the payer. A rest under `min_refund` is kept as dust."""
        row = self._must(payment_id)
        if cost > row.amount:
            log(logger, "mpp_cost_above_escrow", payment_id=payment_id, cost=cost, amount=row.amount)
            cost = row.amount
        due = row.amount - max(0, cost)
        state = None if due == 0 else ("kept" if due < self.min_refund else "owed")
        note = f"below the dust limit of {self.min_refund} base units" if state == "kept" else None
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE mpp_payments SET status = 'delivered', receipt_id = ?, finished_at = ?, job_cost = ?, cost_detail = ?,"
                " refund_due = ?, refund_amount = ?, refund_state = ?, refund_reason = ?, refund_note = ?"
                " WHERE payment_id = ? AND status = 'running'",
                (
                    receipt_id, self._now(), max(0, cost), json.dumps(dict(detail)), due, due, state,
                    NOT_USED_REASON if state else None, note, payment_id,
                ),
            )  # fmt: skip
        return self._must(payment_id)

    def owe_refund(self, payment_id: str, reason: str, receipt_id: str | None = None) -> PaymentRow:
        """Not delivered: the whole amount is owed back. A refund being sent or already sent stays as it is."""
        with self._db.begin(True) as con:
            con.execute(
                f"UPDATE mpp_payments SET {_FULL_REFUND}, refund_reason = ?, receipt_id = COALESCE(?, receipt_id),"
                f" finished_at = COALESCE(finished_at, ?) WHERE payment_id = ? AND status IN ('running', 'delivered')"
                f" AND {_REFUND_OPEN}",
                (reason, receipt_id, self._now(), payment_id),
            )
        return self._must(payment_id)

    def owe_refund_for(self, receipt_id: str, reason: str) -> PaymentRow | None:
        """For work that fails after it was accepted (a benchmark run): by what the payment bought."""
        row = self.by_receipt(receipt_id)
        return None if row is None else self.owe_refund(row.payment_id, reason)

    def mark_refunded(self, payment_id: str, refund_reference: str) -> bool:
        """The operator sent an owed refund by hand. Refused while the service itself is sending one."""
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE mpp_payments SET refund_state = 'sent', refund_reference = ?, refund_amount = refund_due,"
                " refund_sent_at = ?, status = CASE WHEN status = 'refund_owed' THEN 'refunded' ELSE status END"
                " WHERE payment_id = ? AND refund_state = 'owed'",
                (refund_reference, self._now(), payment_id),
            )
            return int(done.rowcount) == 1

    # ---- the refund sender's steps (mpp_refunds.py) --------------------------------------------------

    def refunds_due(self, limit: int = 20, *, since: int = 0, payer_cap: int | None = None) -> list[PaymentRow]:
        """Oldest first, payments for empty requests after all others. Payers who were sent `payer_cap` or more
        since `since` are left out, so that one payer cannot use up what is there for all of them."""
        full = (
            "" if payer_cap is None else " AND payer NOT IN (SELECT payer FROM mpp_payments WHERE refund_state IN"
            " ('sending', 'sent') AND refund_sent_at >= ? GROUP BY payer HAVING SUM(refund_amount) >= ?)"
        )  # fmt: skip
        with self._db.begin(False) as con:
            rows = con.execute(
                f"SELECT {_COLUMNS} FROM mpp_payments WHERE refund_state = 'owed' AND refund_attempts < ?{full}"
                " ORDER BY CASE WHEN refund_reason = ? THEN 1 ELSE 0 END, finished_at, payment_id LIMIT ?",
                (MAX_REFUND_ATTEMPTS, *(() if payer_cap is None else (since, payer_cap)), EMPTY_REQUEST, limit),
            ).fetchall()
        return [self._wrap(_row(row)) for row in rows]

    def refunds_sending(self) -> list[PaymentRow]:
        with self._db.begin(False) as con:
            rows = con.execute(f"SELECT {_COLUMNS} FROM mpp_payments WHERE refund_state = 'sending' ORDER BY refund_sent_at").fetchall()
        return [self._wrap(_row(row)) for row in rows]

    def refund_signed(self, payment_id: str, *, net: int, gas: int, nonce: int, raw: str, tx_hash: str) -> bool:
        """Puts a signed refund on record before it is broadcast. Only from `owed`, and only for an amount
        that, with its gas, is within what is owed: a refund can never exceed what was paid and not used."""
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE mpp_payments SET refund_state = 'sending', refund_amount = ?, refund_gas = ?, refund_nonce = ?,"
                " refund_raw = ?, refund_reference = ?, refund_sent_at = ?"
                " WHERE payment_id = ? AND refund_state = 'owed' AND ? > 0 AND ? >= 0 AND ? + ? <= refund_due"
                " AND refund_due <= amount",
                (net, gas, nonce, raw, tx_hash, self._now(), payment_id, net, gas, net, gas),
            )
            return int(done.rowcount) == 1

    def refund_confirmed(self, payment_id: str, tx_hash: str) -> bool:
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE mpp_payments SET refund_state = 'sent', refund_raw = NULL,"
                " status = CASE WHEN status = 'refund_owed' THEN 'refunded' ELSE status END"
                " WHERE payment_id = ? AND refund_state = 'sending' AND refund_reference = ?",
                (payment_id, tx_hash),
            )
            return int(done.rowcount) == 1

    def refund_failed(self, payment_id: str, note: str) -> bool:
        """The signed refund can never be mined (it reverted, or its nonce went to another transaction): owed
        again, with one more attempt counted."""
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE mpp_payments SET refund_state = 'owed', refund_amount = refund_due, refund_gas = 0,"
                " refund_nonce = NULL, refund_raw = NULL, refund_reference = NULL, refund_sent_at = NULL,"
                " refund_attempts = refund_attempts + 1, refund_note = ? WHERE payment_id = ? AND refund_state = 'sending'",
                (note[:300], payment_id),
            )
            return int(done.rowcount) == 1

    def refund_kept(self, payment_id: str, note: str) -> bool:
        with self._db.begin(True) as con:
            done = con.execute(
                "UPDATE mpp_payments SET refund_state = 'kept', refund_note = ? WHERE payment_id = ? AND refund_state = 'owed'",
                (note[:300], payment_id),
            )
            return int(done.rowcount) == 1

    def refunded_since(self, since: int, reason: str | None = None, payer: str | None = None) -> int:
        """Base units sent back, or being sent, since `since` (the daily cap); only those for `reason`, or
        to `payer`, if given."""
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT COALESCE(SUM(refund_amount), 0) FROM mpp_payments WHERE refund_state IN ('sending', 'sent')"
                " AND refund_sent_at >= ?"
                + ("" if reason is None else " AND refund_reason = ?")
                + ("" if payer is None else " AND payer = ?"),
                (since, *(value for value in (reason, payer) if value is not None)),
            ).fetchone()
        return int(row[0])

    def reconcile(self) -> int:
        """Finds what was paid and can no longer be delivered: a purchase cut off while it ran, and a paid
        benchmark whose run failed. Each becomes a refund of the whole amount. Returns how many it found. Runs
        at start and on the answer jobs' timer (answer_jobs.py), so it is safe on a live service with several
        processes:

        - A purchase whose answer job is known dead is refunded at once: the job was marked failed by a sweep
          (its process stopped), or it is still `running` with a heartbeat older than the one the sweep uses.
          A job in a live process renews its heartbeat, so its payment is left alone.
        - Any other purchase still `running` (a benchmark between payment and acceptance, an answer whose job
          was never stored or that predates the link) only after `STALE_RUNNING_SECONDS`, as before.

        A delivery that comes after the refund was recorded changes nothing: `deliver` and `settle` act only on
        a `running` payment."""
        found = 0
        now = self._now()
        jobs = self._has_table("answer_jobs")
        with self._db.begin(True) as con:
            if jobs:
                found += int(
                    con.execute(
                        f"UPDATE mpp_payments SET {_FULL_REFUND}, finished_at = ?,"
                        " refund_reason = ? WHERE status = 'running' AND product = 'answer' AND payment_id IN"
                        " (SELECT payment_id FROM answer_jobs WHERE payment_id IS NOT NULL"
                        " AND (status = 'failed' OR (status = 'running' AND beat_at < ?)))",
                        (now, INTERRUPTED_REASON, now - JOB_STALE_SECONDS),
                    ).rowcount
                )
            found += int(
                con.execute(
                    f"UPDATE mpp_payments SET {_FULL_REFUND}, finished_at = ?,"
                    " refund_reason = ? WHERE status = 'running' AND created_at < ?",
                    (now, INTERRUPTED_REASON, now - STALE_RUNNING_SECONDS),
                ).rowcount
            )
            if self._has_table("benchmarks", con):
                found += int(
                    con.execute(
                        f"UPDATE mpp_payments SET {_FULL_REFUND}, refund_reason = 'the benchmark run failed'"
                        f" WHERE product = 'benchmark' AND status = 'delivered' AND {_REFUND_OPEN}"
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
        return None if row is None else self._wrap(_row(row))

    def _wrap(self, row: PaymentRow) -> PaymentRow:
        return dataclasses.replace(row, auto_refund=True) if self.auto_refund else row

    def _must(self, payment_id: str) -> PaymentRow:
        row = self.get(payment_id)
        assert row is not None
        return row

    def listing(self, refunds_only: bool = False) -> list[PaymentRow]:
        where = " WHERE refund_state IS NOT NULL" if refunds_only else ""
        with self._db.begin(False) as con:
            rows = con.execute(f"SELECT {_COLUMNS} FROM mpp_payments{where} ORDER BY created_at, payment_id").fetchall()
        return [self._wrap(_row(row)) for row in rows]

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


# Why a payment for a request with no body is owed back (market_api.empty_answer_request). Anyone can cause these
# at will, so they may use only a small part of the daily refund cap (mpp_refunds.py).
EMPTY_REQUEST = "the request had no prompt"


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
        self.ledger = PaymentLedger(database, clock, settings.min_refund)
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
            "price_rule": "the amount in a challenge holds until the challenge expires",
            "refunds": self.refund_how(), "automatic_refunds": self.ledger.auto_refund,
            "min_refund": str(s.min_refund),
        }  # fmt: skip

    def refund_how(self) -> str:
        return REFUND_HOW_AUTO if self.ledger.auto_refund else REFUND_HOW_MANUAL

    def offer(self, amount: int | None, description: str) -> dict[str, Any]:
        """One `x-payment-info` offer for the discovery document. `amount` None: the price varies by request."""
        return {
            "method": "tempo", "intent": "charge", "currency": self.settings.currency,
            "amount": None if amount is None else str(amount), "description": description,
        }  # fmt: skip

    def listing(self, low: int, high: int) -> dict[str, Any]:
        """MPPscan's fields of `x-payment-info`: the USD price, from the least a purchase
        ends up costing to the most a challenge asks for, and how it is paid."""
        mpp = {"method": "tempo", "intent": "charge", "currency": self.settings.currency}
        return {"price": usd_price(low, high, self.settings.decimals), "protocols": [{"mpp": mpp}]}

    # ---- one purchase ---------------------------------------------------------------------------

    def charge(
        self, request: Request, *, product: str, price: Callable[[], int], description: str,
        terms: Mapping[str, Any] | None = None,
    ) -> Paid | Response:  # fmt: skip
        """Call from a route that runs in a worker thread (a plain `def` route), after the request has been
        validated. Returns the response to send as it is (the 402 challenge, or a refusal), or the payment,
        verified on-chain and claimed for this one purchase. `price` is the amount to name in a challenge (for
        an answer: the escrow, the most the job can cost); `terms` say, in the 402's problem body, how the
        amount relates to what is finally charged. `description` goes into the signed challenge, so it must not
        change between the 402 and the paid retry."""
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
                    return self._challenge(fresh.challenge, product, current, _detail(refused), terms)
                amount = current
            return self._challenge(refused, product, amount, None, terms)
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

    def _challenge(
        self, challenge: Any, product: str, amount: int, refused_because: str | None = None,
        terms: Mapping[str, Any] | None = None,
    ) -> Response:  # fmt: skip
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
                if terms:
                    problem["offer"]["pricing"] = dict(terms)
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
        """Delivered at a fixed price: the whole amount is kept."""
        paid.row = self.ledger.deliver(paid.payment_id, receipt_id)
        return paid.row

    def settle(self, paid: Paid, receipt_id: str, cost: int, detail: Mapping[str, Any]) -> PaymentRow:
        """Delivered at market price: `cost` is kept and the rest of the escrow is owed back (and sent, when
        this service sends refunds)."""
        paid.row = self.ledger.settle(paid.payment_id, receipt_id, cost, detail)
        log(
            logger, "mpp_settled", payment_id=paid.payment_id, amount=paid.row.amount, cost=paid.row.job_cost,
            refund_due=paid.row.refund_due, refund_state=paid.row.refund_state,
        )  # fmt: skip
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
    if row.auto_refund:
        how = (
            "This service sends it automatically, less the network fee of the refund transfer, usually within a "
            "minute"
        )
    else:
        how = "It is not automatic: the operator sends it by hand"
    return (
        f"Your payment of {row.amount} base units was taken and nothing was delivered. A refund of {row.refund_due} "
        f"base units to {row.payer} is recorded as owed. {how}. GET /v1/payments/{row.payment_id} shows when it "
        "has been sent and the transaction that sent it."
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
