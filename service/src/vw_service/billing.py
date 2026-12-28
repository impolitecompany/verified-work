"""Per-job billing: a completed job debits its price, and what it really cost is recorded beside it.

The flow for every keyed job billed this way (`/v1/answers` with `VW_BILLING=per_job`, and every shadow job):

1. `hold`: the price is debited before any work, as a hold (`hold:<id>`), trial credit first. A balance that
   cannot cover it is `402 credit_exhausted`; trial credit that may not be spent today because the daily
   trial spend cap is reached, with no paid credit to cover the job, is `429 trial_credit_paused`; trial
   credit that may never be spent again because the lifetime cap (`VW_TRIAL_CREDIT_TOTAL_SPEND_USD`) is
   reached, with no paid credit to cover the job, is `402 trial_credit_ended`. Both caps count holds.
2. The job runs. A job that ends with no answer, or fails, gets its hold back in full (`release`), trial
   credit as trial credit.
3. A completed job keeps the debit and gets a row in `job_costs`: the price, and the execution cost from
   the job's own books (model spend of every attempt, the contract's fees, estimated gas). A job whose
   execution cost is above its price still completes and is flagged `over_price`.

Credit notices go through the `Mailer`, each at most once per grant: one when the balance first falls below
`low_balance_bps` of the last grant, one when it can no longer pay for the cheapest job. A new grant (trial
or paid) starts both over.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import BillingSettings, SignupSettings, micro_to_usd_str
from .db import Connection, has_table
from .errors import ApiError
from .logs import log
from .mailer import Mailer, MailError, Message
from .store import DAY, KeyRow, Store

logger = logging.getLogger("vw_service")

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_costs (
    receipt_id TEXT PRIMARY KEY,
    key_id BIGINT NOT NULL,
    wallet_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    task_class TEXT NOT NULL,
    price_micro BIGINT NOT NULL,
    trial_micro BIGINT NOT NULL,
    hold_reference TEXT NOT NULL,
    model_nano BIGINT NOT NULL,
    fee_micro BIGINT NOT NULL,
    gas_nano BIGINT NOT NULL,
    cost_nano BIGINT NOT NULL,
    over_price BIGINT NOT NULL,
    decided_by TEXT NOT NULL,
    attempts BIGINT NOT NULL,
    settlement_ref TEXT,
    refunded BIGINT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL
)
"""


@dataclass(frozen=True)
class ExecutionCost:
    """What one job cost to run. `model_nano`: model spend of every attempt (in market mode the MPP payments
    the providers reported); `fee_micro`: the settlement contract's fees, flat fee included; `gas_nano`: the
    estimated gas of its settlement; `charged_micro`: what the contract charged the caller account."""

    model_nano: int
    fee_micro: int
    gas_nano: int
    charged_micro: int = 0
    attempts: int = 1
    settlement_ref: str | None = None  # the job key of the settled job (market mode)

    @property
    def total_nano(self) -> int:
        return self.model_nano + self.fee_micro * 1000 + self.gas_nano


@dataclass(frozen=True)
class Hold:
    key_id: int
    reference: str
    price: int
    trial: int  # the part of the price taken from trial credit
    task_class: str
    kind: str

    @property
    def all_trial(self) -> bool:
        return self.trial >= self.price


class Billing:
    def __init__(self, settings: BillingSettings, signup: SignupSettings, store: Store, mailer: Mailer) -> None:
        self.settings, self.signup, self.store, self.mailer = settings, signup, store, mailer
        # Set by the app in market mode: whether the receipt's job was already rejected (MarketStore.price_due_in).
        self.already_rejected: Callable[[Connection, str], bool] | None = None
        # Set by the app with card payments: whether an account's credit refills itself (CardPayments.refills).
        self.refills: Callable[[int], bool] | None = None
        with store.database.begin(True) as con:
            con.execute(SCHEMA)

    @property
    def per_job(self) -> bool:
        return self.settings.per_job

    def price(self, task_class: str, kind: str, key: KeyRow | None = None) -> int:
        """A wallet with its own price pays it for every job and shadow job; any other pays the standard price."""
        if key is not None and key.price_micro is not None:
            return key.price_micro
        return self.settings.price(task_class, kind)

    # ---- the hold ------------------------------------------------------------------------

    def hold(
        self, key: KeyRow, task_class: str, kind: str, *, first: Callable[[Connection], None] | None = None,
        then: Callable[[Connection, Hold], None] | None = None,
    ) -> Hold:  # fmt: skip
        """`first` runs before the debit and `then` after it, in its transaction; what either raises takes nothing.
        `then` writes the job the hold pays for: whoever later finds the job gone gives the hold back through that
        row, so a hold without one would be lost if the process died here."""
        price = self.price(task_class, kind, key)
        reference = f"hold:{kind}:{secrets.token_urlsafe(9)}"
        daily_cap, total_cap = self.signup.daily_trial_spend_micro, self.signup.total_trial_spend_micro
        with self.store.database.begin(True) as con:
            if first is not None:
                first(con)
            trial = self.store.debit_in(
                con, key.id, price, reference, trial_daily_cap_micro=daily_cap, trial_total_cap_micro=total_cap
            )
            hold = None if trial is None else Hold(key.id, reference, price, trial, task_class, kind)
            if hold is not None and then is not None:
                then(con, hold)
        if hold is None:
            current = self.store.get_key(key.id)
            assert current is not None
            daily_left, total_left = self.store.trial_spend_left(daily_cap, total_cap)
            if current.balance_micro >= price and total_left is not None and (daily_left is None or total_left < daily_left):
                # The lifetime cap is what stops this job: waiting for tomorrow does not help.
                raise ApiError(
                    402, "trial_credit_ended",
                    "trial credit can no longer be spent (the service's total trial allowance is used up) and the paid "
                    f"credit does not cover this job; {self.settings.topup_instructions}",
                    price=price, balance=current.balance_micro, trial=current.trial_micro, paid=current.paid_micro,
                    add_credit=self.settings.topup_instructions,
                )  # fmt: skip
            if current.balance_micro >= price:
                raise ApiError(
                    429, "trial_credit_paused",
                    "trial credit cannot be spent for the rest of today (the service's daily trial allowance is used "
                    f"up) and the paid credit does not cover this job; try again after UTC midnight, or {self.settings.topup_instructions}",
                    retry_after=DAY - self.store.now() % DAY, price=price, balance=current.balance_micro,
                    trial=current.trial_micro, paid=current.paid_micro,
                )  # fmt: skip
            self._notify_exhausted(current)
            raise ApiError(
                402, "credit_exhausted",
                f"credit exhausted: this job costs {micro_to_usd_str(price)} USD and the balance is "
                f"{micro_to_usd_str(current.balance_micro)} USD. To add more, {self.settings.topup_instructions}",
                price=price, balance=current.balance_micro, add_credit=self.settings.topup_instructions,
            )  # fmt: skip
        return hold

    def release(self, hold: Hold) -> None:
        """The job ended with no answer or failed: the hold comes back in full."""
        with self.store.database.begin(True) as con:
            self.release_in(con, hold)

    def release_in(self, con: Connection, hold: Hold) -> None:
        """`release` inside a transaction the caller holds (trial credit comes back as trial credit)."""
        self.store.credit_in(con, hold.key_id, hold.price, f"release:{hold.reference}", source=hold.reference)

    def record(self, hold: Hold, receipt_id: str, decided_by: str, cost: ExecutionCost) -> dict[str, Any]:
        """The job completed: the hold stays debited as its price, and its cost is recorded beside it."""
        with self.store.database.begin(True) as con:
            self.record_in(con, hold, receipt_id, decided_by, cost)
        self.recorded(hold, receipt_id, cost)
        return {"price": hold.price, "receipt_id": receipt_id}

    def record_in(self, con: Connection, hold: Hold, receipt_id: str, decided_by: str, cost: ExecutionCost) -> None:
        """`record` inside a transaction the caller holds; the caller calls `recorded` once it is committed."""
        wallet = self.store.wallet_in(con, hold.key_id)
        con.execute(
            "INSERT INTO job_costs (receipt_id, key_id, wallet_id, kind, task_class, price_micro, trial_micro,"
            " hold_reference, model_nano, fee_micro, gas_nano, cost_nano, over_price, decided_by, attempts,"
            " settlement_ref, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                receipt_id, hold.key_id, wallet, hold.kind, hold.task_class, hold.price, hold.trial, hold.reference,
                cost.model_nano, cost.fee_micro, cost.gas_nano, cost.total_nano, int(cost.total_nano > hold.price * 1000),
                decided_by, cost.attempts, cost.settlement_ref, self.store.now(),
            ),
        )  # fmt: skip
        if self.already_rejected is not None and self.already_rejected(con, receipt_id):
            self.refund_rejected_in(con, receipt_id)

    def recorded(self, hold: Hold, receipt_id: str, cost: ExecutionCost) -> None:
        """After a completed job's record is committed: the over-price flag in the log, and the credit notices."""
        if cost.total_nano > hold.price * 1000:
            log(
                logger, "job_over_price", receipt_id=receipt_id, key_id=hold.key_id, kind=hold.kind,
                price=hold.price, cost_nano=cost.total_nano,
            )  # fmt: skip
        self.after_debit(hold.key_id)

    def charge(self, key: KeyRow, task_class: str, kind: str, run: Callable[[], Any], outcome: Callable[[Any], Any]) -> Any:
        """Hold, run, then record or release. `outcome(result)` gives (receipt_id, completed, decided_by, cost)."""
        hold = self.hold(key, task_class, kind)
        try:
            result = run()
        except BaseException:
            self.release(hold)
            raise
        receipt_id, completed, decided_by, cost = outcome(result)
        if completed:
            self.record(hold, receipt_id, decided_by, cost)
        else:
            self.release(hold)
        return result, hold

    # ---- refunds of rejected settlements (market mode) ---------------------------------------

    def refund_rejected_in(self, con: Connection, receipt_id: str) -> bool:
        """A billed job whose settlement the contract rejected: the price comes back, once, in the caller's
        transaction. False when the receipt was not billed per job (the caller then refunds the old way)."""
        row = con.execute(
            "SELECT key_id, price_micro, hold_reference, refunded FROM job_costs WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        if row is None:
            return False
        if not int(row[3]):
            con.execute("UPDATE job_costs SET refunded = 1 WHERE receipt_id = ?", (receipt_id,))
            self.store.credit_in(con, int(row[0]), int(row[1]), f"refund:{receipt_id}", source=str(row[2]))
        return True

    def unresolved_holds(self, older_than: int = 3600) -> list[dict[str, Any]]:
        """Reads only: per-job holds older than `older_than` seconds that were neither kept as a price nor given back,
        and that no open job accounts for. `job` says what is left of the job that took the hold, if anything."""
        jobs = [(table, status) for table, status in (("answer_jobs", "status"), ("shadow_jobs", "status")) if has_table(self.store.database, table)]
        found = []
        with self.store.database.begin(False) as con:
            rows = con.execute(
                "SELECT l.key_id, l.reference, -l.amount_micro, -l.trial_micro, l.created_at FROM ledger l"
                " WHERE l.kind = 'debit' AND (l.reference LIKE 'hold:answer:%' OR l.reference LIKE 'hold:shadow:%')"
                " AND l.created_at < ? AND NOT EXISTS (SELECT 1 FROM job_costs c WHERE c.hold_reference = l.reference)"
                " AND NOT EXISTS (SELECT 1 FROM ledger g WHERE g.kind = 'credit' AND (g.source = l.reference"
                " OR g.reference = 'release:' || l.reference)) ORDER BY l.id",
                (self.store.now() - older_than,),
            ).fetchall()
            for wallet, reference, price, trial, created in rows:
                states = [
                    str(row[0]) for table, status in jobs
                    for row in con.execute(f"SELECT {status} FROM {table} WHERE hold_reference = ?", (reference,)).fetchall()
                ]  # fmt: skip
                if not {"running", "queued"} & set(states):
                    found.append({
                        "wallet": int(wallet), "reference": str(reference), "price_micro": int(price),
                        "trial_micro": int(trial), "created_at": int(created), "job": states[0] if states else None,
                    })  # fmt: skip
        return found

    # ---- notices ---------------------------------------------------------------------------

    def after_debit(self, key_id: int) -> None:
        current = self.store.get_key(key_id)
        if current is None or current.account_id is None:
            return
        with self.store.database.begin(False) as con:
            grant = con.execute("SELECT last_grant_micro FROM accounts WHERE id = ?", (current.account_id,)).fetchone()
        last_grant = int(grant[0]) if grant else 0
        low = last_grant and current.balance_micro * 10_000 < last_grant * self.settings.low_balance_bps
        if low and not (self.refills is not None and self.refills(current.account_id)):
            self._notify_once(current, "low_notified_at", "low_balance")
        if current.balance_micro < self.settings.lowest_price:
            self._notify_exhausted(current)

    def _notify_exhausted(self, key: KeyRow) -> None:
        if key.account_id is not None:
            self._notify_once(key, "exhausted_notified_at", "credit_exhausted")

    def _notify_once(self, key: KeyRow, column: str, kind: str) -> None:
        assert column in ("low_notified_at", "exhausted_notified_at")
        with self.store.database.begin(True) as con:
            claimed = con.execute(
                f"UPDATE accounts SET {column} = ? WHERE id = ? AND {column} IS NULL", (self.store.now(), key.account_id)
            ).rowcount
        if claimed != 1:
            return
        from .accounts import contact_of

        address = contact_of(self.store, key.account_id)  # type: ignore[arg-type]
        if address is None:
            return
        balance = micro_to_usd_str(key.balance_micro)
        if kind == "low_balance":
            subject = "Your verified work credit is running low"
            text = f"The balance of your account is {balance} USD. To add more, {self.settings.topup_instructions}."
        else:
            subject = "Your verified work credit is used up"
            text = (
                f"The balance of your account is {balance} USD, which does not cover another job; new jobs are refused "
                f"with 402 credit_exhausted. To add more, {self.settings.topup_instructions}."
            )
        try:
            self.mailer.send(Message(address, subject, text, kind))
        except MailError:
            log(logger, "notice_not_sent", account_id=key.account_id, kind=kind)
        else:
            log(logger, "notice", account_id=key.account_id, kind=kind)

    # ---- reports -----------------------------------------------------------------------------

    def report(self, since: int) -> dict[str, Any]:
        """Price against execution cost per kind and task class since `since`, the jobs whose cost was above
        their price, and (market mode) how the billed jobs stand on-chain."""
        with self.store.database.begin(False) as con:
            rows = con.execute(
                "SELECT kind, task_class, COUNT(*), SUM(price_micro), SUM(cost_nano), SUM(over_price), SUM(trial_micro)"
                " FROM job_costs WHERE created_at >= ? AND refunded = 0 GROUP BY kind, task_class ORDER BY kind, task_class",
                (since,),
            ).fetchall()
            flagged = con.execute(
                "SELECT receipt_id, key_id, kind, task_class, price_micro, cost_nano, created_at FROM job_costs"
                " WHERE created_at >= ? AND over_price = 1 ORDER BY created_at DESC LIMIT 50",
                (since,),
            ).fetchall()
        settled: list[Any] = []
        if has_table(self.store.database, "market_jobs"):  # only in market mode
            with self.store.database.begin(False) as con:
                settled = con.execute(
                    "SELECT j.status, COUNT(*) FROM job_costs c JOIN market_jobs j ON j.receipt_id = c.receipt_id"
                    " WHERE c.created_at >= ? GROUP BY j.status",
                    (since,),
                ).fetchall()
        groups = [
            {
                "kind": str(r[0]), "task_class": str(r[1]), "jobs": int(r[2]), "price_micro": int(r[3]),
                "cost_nano": int(r[4]), "margin_nano": int(r[3]) * 1000 - int(r[4]), "over_price_jobs": int(r[5]),
                "paid_from_trial_micro": int(r[6]),
            }
            for r in rows
        ]  # fmt: skip
        return {
            "since": since,
            "by_kind_and_class": groups,
            "totals": {
                "jobs": sum(g["jobs"] for g in groups),
                "price_micro": sum(g["price_micro"] for g in groups),
                "cost_nano": sum(g["cost_nano"] for g in groups),
                "margin_nano": sum(g["margin_nano"] for g in groups),
                "over_price_jobs": sum(g["over_price_jobs"] for g in groups),
            },
            "over_price": [
                {
                    "receipt_id": str(r[0]), "key_id": int(r[1]), "kind": str(r[2]), "task_class": str(r[3]),
                    "price_micro": int(r[4]), "cost_nano": int(r[5]), "created_at": int(r[6]),
                }
                for r in flagged
            ],
            "settlement": {str(r[0]): int(r[1]) for r in settled},
        }
