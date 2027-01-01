"""Card payments through Stripe: credit bought on Stripe's page, and automatic top-ups with a saved card.

- `POST /v1/credit/checkout` opens a Stripe page for one payment. Card details never reach this service.
- Credit is added when Stripe confirms the payment (a signed webhook, or our own question to Stripe), once per
  payment, whatever the number of confirmations. A browser coming back from Stripe proves nothing.
- Automatic charges follow a rule the customer set while signed in: a top-up when paid credit falls below an
  amount, a fixed credit every month, or both, never more than `monthly_max` in one calendar month (UTC).
- An automatic charge is written down before Stripe is asked, and asked again under the same idempotency key,
  so a process that dies in between charges nobody twice. A declined charge pauses the rule and tells the customer.
- A refund or a dispute at Stripe takes paid credit back, together never more than the payment added. Paid credit is
  one balance: when some of it is spent, what is left is taken whichever payment it came from.
- `VW_CARD_PAYMENTS=test` uses Stripe's test cards, which cost nothing, so there only the accounts in
  `VW_CARD_TEST_ACCOUNTS` can pay. Test and live customers and payments are kept apart.

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import calendar
import json
import logging
import os
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .accounts import contact_of
from .config import MICRO, CardSettings, ConfigError
from .db import Connection
from .errors import ApiError
from .logs import log
from .mailer import Mailer, MailError, Message
from .store import DAY, MONTH, KeyRow, Store, window_bounds
from .stripe_api import Stripe, StripeRefused, StripeUnclear, verified_event

logger = logging.getLogger("vw_service")
CENT = MICRO // 100
RETRY_SECONDS = 60  # longer than one attempt can take, so two copies never ask at the same time
GIVE_UP_SECONDS = 20 * 3600  # Stripe forgets an idempotency key after 24 hours; asking later could charge again
RECHECK_SECONDS = 5  # while the customer waits on the page
SESSION_SECONDS = DAY  # how long Stripe keeps a payment page open
CHECKOUTS_PER_DAY = 30
TAKEN = "card_refund:"  # ledger reference of credit taken back after a refund or a dispute

SCHEMA = """
CREATE TABLE IF NOT EXISTS card_accounts (
    account_id BIGINT NOT NULL,
    live BIGINT NOT NULL,
    wallet_id BIGINT NOT NULL,
    customer TEXT NOT NULL,
    card TEXT,
    brand TEXT NOT NULL DEFAULT '',
    last4 TEXT NOT NULL DEFAULT '',
    rule TEXT,
    monthly_next BIGINT,
    paused TEXT,
    capped_month BIGINT,
    PRIMARY KEY (account_id, live)
);
CREATE TABLE IF NOT EXISTS card_payments (
    id TEXT PRIMARY KEY,
    account_id BIGINT NOT NULL,
    live BIGINT NOT NULL,
    wallet_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    amount_micro BIGINT NOT NULL,
    status TEXT NOT NULL,
    session TEXT,
    intent TEXT,
    customer TEXT,
    card TEXT,
    rule TEXT,
    card_due BIGINT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    next_try BIGINT NOT NULL,
    paid_at BIGINT,
    refunded_micro BIGINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS card_payments_account ON card_payments(account_id);
CREATE INDEX IF NOT EXISTS card_payments_intent ON card_payments(intent);
CREATE TABLE IF NOT EXISTS card_disputes (
    id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL,
    claimed_micro BIGINT NOT NULL,
    taken_micro BIGINT NOT NULL,
    status TEXT NOT NULL
)
"""


class AutoRule(BaseModel):
    """Micro-dollars, whole dollars only."""

    model_config = ConfigDict(extra="forbid")
    below: int | None = Field(default=None, description="top up when paid credit falls below this")
    topup: int | None = Field(default=None, description="how much each top-up adds")
    monthly: int | None = Field(default=None, description="credit bought every month, from one month after the rule is set")
    monthly_max: int = Field(description="most that is charged automatically in one calendar month (UTC), both kinds together")


class CheckoutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: int = Field(description="credit to buy, micro-dollars, whole dollars only")
    auto: AutoRule | None = Field(default=None, description="also save the card and charge it by this rule (signed-in session only)")


class CheckoutOut(BaseModel):
    payment_id: str
    url: str = Field(description="Stripe's payment page; open it in a browser")
    expires_at: int


class PaymentOut(BaseModel):
    payment_id: str
    kind: str = Field(description="checkout, topup or monthly")
    amount: int
    status: str = Field(description="open, charging, paid, failed, expired or unclear")
    refunded: int
    created_at: int
    paid_at: int | None


class CardOut(BaseModel):
    brand: str
    last4: str


class CreditOut(BaseModel):
    enabled: bool = Field(description="whether this account can pay by card here")
    test_mode: bool
    minimum: int
    maximum: int
    card: CardOut | None = Field(description="the card saved for automatic charges")
    auto: AutoRule | None
    monthly_next: int | None
    paused: str | None = Field(description="why automatic charges stopped; saving the rule again resumes them")
    auto_charged_this_month: int
    payments: list[PaymentOut]


@dataclass(frozen=True)
class Payment:
    id: str
    account_id: int
    wallet_id: int
    kind: str
    amount: int
    status: str
    session: str | None
    intent: str | None
    customer: str | None
    card: str | None
    created_at: int
    paid_at: int | None
    refunded: int

    def shown(self) -> dict[str, Any]:
        return {
            "payment_id": self.id, "kind": self.kind, "amount": self.amount, "status": self.status,
            "refunded": self.refunded, "created_at": self.created_at, "paid_at": self.paid_at,
        }  # fmt: skip


COLUMNS = "id, account_id, wallet_id, kind, amount_micro, status, session, intent, customer, card, created_at, paid_at, refunded_micro"


def _payment(row: Any) -> Payment:
    return Payment(*row)


def month_later(now: int) -> int:
    """The same time one month on; the last day of a shorter month."""
    at = datetime.fromtimestamp(now, UTC)
    year, month = at.year + at.month // 12, at.month % 12 + 1
    day = min(at.day, calendar.monthrange(year, month)[1])
    return int(at.replace(year=year, month=month, day=day).timestamp())


class CardPayments:
    def __init__(
        self, settings: CardSettings, store: Store, mailer: Mailer, credit_url: str, *,
        env: Mapping[str, str] = os.environ, transport: httpx.BaseTransport | None = None,
    ) -> None:  # fmt: skip
        self.settings, self.store, self.mailer, self.credit_url = settings, store, mailer, credit_url
        key, self._webhook_secret = env.get("VW_STRIPE_SECRET_KEY", "").strip(), env.get("VW_STRIPE_WEBHOOK_SECRET", "").strip()
        if not key.startswith((f"sk_{settings.mode}_", f"rk_{settings.mode}_")):
            raise ConfigError(f"VW_CARD_PAYMENTS={settings.mode} needs a Stripe {settings.mode} key in VW_STRIPE_SECRET_KEY")
        if not self._webhook_secret.startswith("whsec_"):
            raise ConfigError("VW_CARD_PAYMENTS needs the webhook's signing secret in VW_STRIPE_WEBHOOK_SECRET")
        if not credit_url.startswith("https://"):
            raise ConfigError("VW_CARD_PAYMENTS needs VW_FRONTEND_URL, the https address customers return to after paying")
        self.live = int(settings.mode == "live")
        self.stripe = Stripe(key, transport)
        with store.database.begin(True) as con:
            for statement in SCHEMA.split(";"):
                con.execute(statement)

    # ---- what a customer asks for ---------------------------------------------------------

    def allowed(self, account_id: int | None) -> bool:
        return account_id is not None and (bool(self.live) or account_id in self.settings.test_accounts)

    def check_amount(self, amount: int, what: str) -> None:
        low, high = self.settings.minimum_micro, self.settings.maximum_micro
        if amount % MICRO or not low <= amount <= high:
            raise ApiError(
                422, "bad_amount",
                f"{what} must be whole dollars from {dollars(low)} to {dollars(high)}, in micro-dollars",
                minimum=low, maximum=high,
            )  # fmt: skip

    def check_rule(self, rule: AutoRule) -> None:
        if (rule.below is None) != (rule.topup is None):
            raise ApiError(422, "bad_auto_rule", "below and topup go together")
        if rule.topup is None and rule.monthly is None:
            raise ApiError(422, "bad_auto_rule", "name a top-up, a monthly credit, or both")
        for amount, what in ((rule.topup, "topup"), (rule.monthly, "monthly")):
            if amount is not None:
                self.check_amount(amount, what)
        if rule.below is not None and (rule.below % MICRO or not MICRO <= rule.below <= self.settings.maximum_micro):
            raise ApiError(422, "bad_auto_rule", "below must be whole dollars, at least $1, in micro-dollars")
        needed = (rule.topup or 0) + (rule.monthly or 0)
        if rule.monthly_max % MICRO or not needed <= rule.monthly_max <= self.settings.maximum_monthly_micro:
            raise ApiError(
                422, "bad_auto_rule",
                f"monthly_max must be whole dollars, at least {dollars(needed)} for this rule and at most "
                f"{dollars(self.settings.maximum_monthly_micro)}, in micro-dollars",
            )  # fmt: skip

    def checkout(self, key: KeyRow, amount: int, rule: AutoRule | None) -> dict[str, Any]:
        assert key.account_id is not None
        self.check_amount(amount, "amount")
        if rule is not None:
            self.check_rule(rule)
        if not self.store.window_hit("card_checkout", str(key.account_id), DAY, CHECKOUTS_PER_DAY):
            raise ApiError(429, "too_many_checkouts", "too many payment pages opened today",
                           retry_after=DAY - self.store.now() % DAY)  # fmt: skip
        now, payment_id = self.store.now(), "pay_" + secrets.token_urlsafe(15)
        with self.store.database.begin(True) as con:
            saved = con.execute(
                "SELECT customer FROM card_accounts WHERE account_id = ? AND live = ?", (key.account_id, self.live)
            ).fetchone()
            con.execute(
                "INSERT INTO card_payments (id, account_id, live, wallet_id, kind, amount_micro, status, rule, created_at, next_try)"
                " VALUES (?, ?, ?, ?, 'checkout', ?, 'open', ?, ?, ?)",
                (
                    payment_id, key.account_id, self.live, key.wallet_id, amount, rule.model_dump_json() if rule else None,
                    now, now + SESSION_SECONDS + 3600,
                ),
            )  # fmt: skip
        form = {
            "mode": "payment",
            "payment_method_types[0]": "card",  # Apple Pay and Google Pay come with it; every one of them pays at once
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": str(amount // CENT),
            "line_items[0][price_data][product_data][name]": "Impolite API credit",
            "adaptive_pricing[enabled]": "false",
            "metadata[payment_id]": payment_id,
            "payment_intent_data[metadata][payment_id]": payment_id,
            "saved_payment_method_options[payment_method_save]": "enabled",
            "expires_at": str(now + SESSION_SECONDS - 60),
            "success_url": f"{self.credit_url}?payment={payment_id}",
            "cancel_url": self.credit_url,
        }
        if saved is not None:
            form["customer"] = str(saved[0])
        else:
            form["customer_creation"] = "always"
            contact = contact_of(self.store, key.account_id)
            if contact:
                form["customer_email"] = contact
        if rule is not None:
            form["payment_intent_data[setup_future_usage]"] = "off_session"
            form["custom_text[submit][message]"] = consent(rule)
        try:
            session = self.stripe.post("/v1/checkout/sessions", form, payment_id)
        except (StripeRefused, StripeUnclear) as error:
            log(logger, "card_checkout_failed", payment_id=payment_id, reason=str(error))
            with self.store.database.begin(True) as con:
                con.execute("UPDATE card_payments SET status = 'failed' WHERE id = ? AND status = 'open'", (payment_id,))
            raise ApiError(503, "card_payments_unavailable", "the payment page could not be opened; try again shortly") from None
        with self.store.database.begin(True) as con:
            con.execute("UPDATE card_payments SET session = ? WHERE id = ?", (str(session["id"]), payment_id))
        log(logger, "card_checkout", payment_id=payment_id, account_id=key.account_id, amount=amount, auto=rule is not None)
        return {"payment_id": payment_id, "url": str(session["url"]), "expires_at": int(session["expires_at"])}

    def find(self, account_id: int, payment_id: str) -> Payment:
        with self.store.database.begin(False) as con:
            row = con.execute(
                f"SELECT {COLUMNS} FROM card_payments WHERE id = ? AND account_id = ? AND live = ?", (payment_id, account_id, self.live)
            ).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "no such payment in this account")
        return _payment(row)

    def look(self, account_id: int, payment_id: str) -> Payment:
        """The payment for a customer who waits for it: Stripe is asked when its confirmation has not arrived."""
        payment = self.find(account_id, payment_id)
        if payment.status == "open" and payment.session and self.store.window_hit("card_look", payment_id, RECHECK_SECONDS, 1):
            self._check_session(payment)
            payment = self.find(account_id, payment_id)
        return payment

    def overview(self, key: KeyRow) -> dict[str, Any]:
        assert key.account_id is not None
        with self.store.database.begin(False) as con:
            row = con.execute(
                "SELECT brand, last4, rule, monthly_next, paused, card FROM card_accounts WHERE account_id = ? AND live = ?",
                (key.account_id, self.live),
            ).fetchone()
            rows = con.execute(
                f"SELECT {COLUMNS} FROM card_payments WHERE account_id = ? AND live = ? AND status <> 'open'"
                " ORDER BY created_at DESC, id LIMIT 20",
                (key.account_id, self.live),
            ).fetchall()
            charged = self._charged_in(con, key.account_id)
        return {
            "enabled": self.allowed(key.account_id), "test_mode": not self.live,
            "minimum": self.settings.minimum_micro, "maximum": self.settings.maximum_micro,
            "card": {"brand": str(row[0]), "last4": str(row[1])} if row and row[5] else None,
            "auto": json.loads(row[2]) if row and row[2] else None,
            "monthly_next": row[3] if row else None, "paused": row[4] if row else None,
            "auto_charged_this_month": charged, "payments": [_payment(r).shown() for r in rows],
        }  # fmt: skip

    def set_rule(self, account_id: int, rule: AutoRule | None) -> None:
        """Sets, resumes or (None) stops the automatic charges of a saved card."""
        if rule is not None:
            self.check_rule(rule)
        with self.store.database.begin(True) as con:
            row = con.execute(
                "SELECT card, rule, monthly_next FROM card_accounts WHERE account_id = ? AND live = ?", (account_id, self.live)
            ).fetchone()
            if rule is not None and (row is None or not row[0]):
                raise ApiError(409, "no_saved_card", "no card is saved; send this rule with POST /v1/credit/checkout instead")
            if row is not None:
                self._write_rule_in(con, account_id, rule, row[1], row[2])
        log(logger, "card_rule", account_id=account_id, on=rule is not None)

    def _write_rule_in(self, con: Connection, account_id: int, rule: AutoRule | None, before: Any, monthly_next: Any) -> None:
        # Changing the rest of the rule does not move the day of an existing monthly credit.
        had = AutoRule.model_validate_json(before).monthly if before else None
        after = None if rule is None or rule.monthly is None else monthly_next if had and monthly_next else month_later(self.store.now())
        con.execute(
            "UPDATE card_accounts SET rule = ?, monthly_next = ?, paused = NULL, capped_month = NULL WHERE account_id = ? AND live = ?",
            (None if rule is None else rule.model_dump_json(), after, account_id, self.live),
        )

    def forget_card(self, account_id: int) -> None:
        with self.store.database.begin(True) as con:
            row = con.execute("SELECT card FROM card_accounts WHERE account_id = ? AND live = ?", (account_id, self.live)).fetchone()
            con.execute(
                "UPDATE card_accounts SET card = NULL, brand = '', last4 = '', rule = NULL, monthly_next = NULL, paused = NULL"
                " WHERE account_id = ? AND live = ?",
                (account_id, self.live),
            )
            # A payment just made must not bring the card back.
            con.execute("UPDATE card_payments SET card_due = 0, rule = NULL WHERE account_id = ? AND live = ?", (account_id, self.live))
        if row is not None and row[0]:
            try:
                self.stripe.post(f"/v1/payment_methods/{row[0]}/detach", {}, f"detach-{row[0]}")
            except (StripeRefused, StripeUnclear) as error:
                # Nothing here charges it any more; it only stays listed at Stripe.
                log(logger, "card_not_detached", account_id=account_id, reason=str(error))

    def refills(self, account_id: int) -> bool:
        """Whether an automatic top-up is on for this account, so that a low-balance notice would be noise."""
        with self.store.database.begin(False) as con:
            row = con.execute(
                "SELECT rule, paused FROM card_accounts WHERE account_id = ? AND live = ?", (account_id, self.live)
            ).fetchone()
        return bool(row and row[0] and not row[1] and AutoRule.model_validate_json(row[0]).topup)

    # ---- what Stripe tells us -------------------------------------------------------------

    def webhook(self, payload: bytes, signature: str) -> None:
        event = verified_event(payload, signature, self._webhook_secret, self.store.now())
        if event is None:
            raise ApiError(400, "bad_signature", "this is not a recent event signed by Stripe")
        kind, thing = str(event.get("type")), (event.get("data") or {}).get("object")
        if bool(event.get("livemode")) != bool(self.live) or not isinstance(thing, dict):
            log(logger, "card_event_ignored", kind=kind, reason="mode")
            return
        if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            self._session_is(thing)
        elif kind == "checkout.session.expired":
            self._set_status(_payment_id(thing), "open", "expired")
        elif kind == "payment_intent.succeeded":
            self._intent_paid(thing)
        elif kind == "charge.refunded":
            self._refunded(thing)
        elif kind == "refund.failed":
            log(logger, "card_refund_failed", refund=str(thing.get("id")), intent=str(thing.get("payment_intent")))
        elif kind in ("charge.dispute.created", "charge.dispute.closed"):
            self._disputed(thing, closed=kind.endswith("closed"))

    def _session_is(self, session: Mapping[str, Any]) -> None:
        if session.get("payment_status") == "paid":
            self._settle(_payment_id(session), session.get("amount_total"), session.get("currency"),
                         session.get("payment_intent"), session.get("customer"))  # fmt: skip
        elif session.get("status") == "expired":
            self._set_status(_payment_id(session), "open", "expired")

    def _intent_paid(self, intent: Mapping[str, Any]) -> None:
        self._settle(_payment_id(intent), intent.get("amount_received"), intent.get("currency"), intent.get("id"), intent.get("customer"))

    def _set_status(self, payment_id: str, before: str, after: str) -> None:
        with self.store.database.begin(True) as con:
            con.execute("UPDATE card_payments SET status = ? WHERE id = ? AND status = ?", (after, payment_id, before))

    def _settle(self, payment_id: str, cents: Any, currency: Any, intent: Any, customer: Any) -> None:
        """Stripe says this payment was made: its credit is added, unless it already was."""
        with self.store.database.begin(True) as con:
            row = con.execute(
                f"SELECT {COLUMNS} FROM card_payments WHERE id = ? AND live = ?", (payment_id, self.live)
            ).fetchone()
            payment = None if row is None else _payment(row)
            if payment is not None and payment.status == "paid":
                return
            if payment is None or type(cents) is not int or cents * CENT != payment.amount or currency != "usd" or not intent:
                # Money we cannot place. Asking Stripe to send it again would not help; a person has to look.
                log(logger, "card_payment_unmatched", payment_id=payment_id, intent=str(intent), cents=str(cents), currency=str(currency))
                return
            self.store.credit_in(con, payment.wallet_id, payment.amount, f"card:{payment.id}", funding="paid")
            con.execute(
                "UPDATE card_payments SET status = 'paid', intent = ?, customer = ?, paid_at = ?,"
                " card_due = CASE WHEN rule IS NULL THEN 0 ELSE 1 END, next_try = ? WHERE id = ?",
                (str(intent), str(customer or ""), self.store.now(), self.store.now(), payment.id),
            )
            if customer:
                con.execute(
                    "INSERT INTO card_accounts (account_id, live, wallet_id, customer) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT (account_id, live) DO NOTHING",
                    (payment.account_id, self.live, payment.wallet_id, str(customer)),
                )
        log(logger, "card_paid", payment_id=payment.id, account_id=payment.account_id, kind=payment.kind, amount=payment.amount)
        if payment.kind != "checkout":
            self._tell(
                payment.account_id, "auto_charged", f"{dollars(payment.amount)} of credit added",
                f"Your saved card was charged {dollars(payment.amount)} and the credit is on your account "
                f"({'monthly credit' if payment.kind == 'monthly' else 'automatic top-up'}).",
            )  # fmt: skip

    def _take_back_in(self, con: Connection, payment: Payment, amount: int, reference: str) -> int:
        """Takes up to `amount` of paid credit back; what was already spent is ours to lose, and is logged."""
        balance, trial = con.execute("SELECT balance_micro, trial_micro FROM keys WHERE id = ?", (payment.wallet_id,)).fetchone()
        taken = min(amount, int(balance) - int(trial))
        if taken > 0:
            # A cap of zero keeps trial credit out of it.
            self.store.debit_in(con, payment.wallet_id, taken, TAKEN + reference, trial_daily_cap_micro=0)
        if taken < amount:
            log(logger, "card_credit_already_spent", payment_id=payment.id, short=amount - max(0, taken))
        return max(0, taken)

    def _by_intent_in(self, con: Connection, intent: Any) -> Payment | None:
        row = con.execute(
            f"SELECT {COLUMNS} FROM card_payments WHERE intent = ? AND live = ? AND status = 'paid'", (str(intent), self.live)
        ).fetchone()
        return None if row is None else _payment(row)

    def _refunded(self, charge: Mapping[str, Any]) -> None:
        total = int(charge.get("amount_refunded") or 0) * CENT  # of all refunds of this charge so far
        with self.store.database.begin(True) as con:
            payment = self._by_intent_in(con, charge.get("payment_intent"))
            if payment is None:
                known = con.execute("SELECT 1 FROM card_payments WHERE id = ?", (_payment_id(charge),)).fetchone()
                if known is not None:
                    raise ApiError(409, "payment_not_confirmed_yet", "send this event again after the payment's own")
                log(logger, "card_refund_unmatched", intent=str(charge.get("payment_intent")))
                return
            if total <= payment.refunded:
                return
            due = min(total - payment.refunded, self._unclaimed_in(con, payment))
            taken = self._take_back_in(con, payment, due, f"{payment.id}:{total}")
            con.execute("UPDATE card_payments SET refunded_micro = ? WHERE id = ?", (total, payment.id))
        log(logger, "card_refunded", payment_id=payment.id, total=total, credit_taken=taken)

    def _unclaimed_in(self, con: Connection, payment: Payment, besides: str = "") -> int:
        """What refunds and disputes have not claimed of a payment yet, leaving the dispute `besides` out."""
        row = con.execute(
            "SELECT COALESCE(SUM(claimed_micro), 0) FROM card_disputes WHERE payment_id = ? AND id <> ?", (payment.id, besides)
        ).fetchone()
        return max(0, payment.amount - payment.refunded - int(row[0] if row else 0))

    def _is_ours(self, intent: Any) -> bool:
        """Asks Stripe whether a payment belongs to one we opened: a dispute does not carry our payment id."""
        try:
            found = self.stripe.get(f"/v1/payment_intents/{intent}")
        except StripeRefused:
            return False
        except StripeUnclear:
            raise ApiError(503, "card_payments_unavailable", "send this event again later") from None
        with self.store.database.begin(False) as con:
            return con.execute("SELECT 1 FROM card_payments WHERE id = ?", (_payment_id(found),)).fetchone() is not None

    def _disputed(self, dispute: Mapping[str, Any], closed: bool) -> None:
        """An open dispute takes the credit back and stops automatic charges; one we win returns the credit."""
        dispute_id, won = str(dispute.get("id")), dispute.get("status") in ("won", "warning_closed")
        intent = dispute.get("payment_intent")
        with self.store.database.begin(False) as con:
            confirmed = self._by_intent_in(con, intent) is not None
        if not confirmed:
            if intent and self._is_ours(intent):
                raise ApiError(409, "payment_not_confirmed_yet", "send this event again after the payment's own")
            log(logger, "card_dispute_unmatched", dispute=dispute_id)
            return
        with self.store.database.begin(True) as con:
            payment = self._by_intent_in(con, intent)
            assert payment is not None  # a paid payment stays paid
            row = con.execute("SELECT taken_micro, status FROM card_disputes WHERE id = ?", (dispute_id,)).fetchone()
            if row is None:
                due = 0 if closed and won else min(int(dispute.get("amount") or 0) * CENT, self._unclaimed_in(con, payment))
                taken = self._take_back_in(con, payment, due, dispute_id)
                con.execute(
                    "INSERT INTO card_disputes (id, payment_id, claimed_micro, taken_micro, status) VALUES (?, ?, ?, ?, ?)",
                    (dispute_id, payment.id, due, taken, "closed" if closed else "open"),
                )
                if not (closed and won):
                    con.execute(
                        "UPDATE card_accounts SET paused = 'payment_disputed' WHERE account_id = ? AND live = ? AND rule IS NOT NULL",
                        (payment.account_id, self.live),
                    )
            elif closed and str(row[1]) == "open":
                con.execute(
                    "UPDATE card_disputes SET status = 'closed', claimed_micro = CASE WHEN ? THEN 0 ELSE claimed_micro END WHERE id = ?",
                    (won, dispute_id),
                )
                # What was refunded while the dispute was open is not given back.
                back = min(int(row[0]), self._unclaimed_in(con, payment, besides=dispute_id)) if won else 0
                if back:
                    self.store.credit_in(con, payment.wallet_id, back, f"card_dispute_won:{dispute_id}", source=TAKEN + dispute_id)
        log(logger, "card_dispute", payment_id=payment.id, dispute=dispute_id, closed=closed, won=won)

    # ---- automatic charges ----------------------------------------------------------------

    def tick(self) -> None:
        """Everything that is due: charges the rules ask for, charges to ask about again, cards to save, payment
        pages whose end nobody reported. Safe in several processes: each piece of work is claimed first."""
        self._open_charges()
        now = self.store.now()
        with self.store.database.begin(False) as con:
            due = con.execute(
                "SELECT id FROM card_payments WHERE live = ? AND next_try <= ?"
                " AND (status IN ('open', 'charging') OR card_due = 1) ORDER BY created_at LIMIT 50",
                (self.live, now),
            ).fetchall()
        for (payment_id,) in due:
            with self.store.database.begin(True) as con:
                claimed = con.execute(
                    "UPDATE card_payments SET next_try = ? WHERE id = ? AND next_try <= ?", (now + RETRY_SECONDS, payment_id, now)
                ).rowcount
                row = con.execute(f"SELECT {COLUMNS} FROM card_payments WHERE id = ?", (payment_id,)).fetchone()
            if claimed != 1:
                continue
            payment = _payment(row)
            try:
                if payment.status == "charging":
                    self._charge(payment)
                elif payment.status == "open":
                    self._check_session(payment, last=True)
                elif payment.status == "paid":
                    self._save_card(payment)
            except Exception:
                logger.exception("card payment %s could not be moved on", payment_id)

    def _charged_in(self, con: Connection, account_id: int) -> int:
        start, _ = window_bounds(self.store.now(), MONTH)
        row = con.execute(
            "SELECT COALESCE(SUM(amount_micro), 0) FROM card_payments WHERE account_id = ? AND live = ? AND kind <> 'checkout'"
            " AND status IN ('charging', 'paid', 'unclear') AND created_at >= ?",
            (account_id, self.live, start),
        ).fetchone()
        return int(row[0])

    def _open_charges(self) -> None:
        with self.store.database.begin(False) as con:
            accounts = con.execute(
                "SELECT c.account_id, c.rule, c.monthly_next, k.balance_micro - k.trial_micro FROM card_accounts c"
                " JOIN keys k ON k.id = c.wallet_id WHERE c.live = ? AND c.rule IS NOT NULL AND c.paused IS NULL AND c.card IS NOT NULL",
                (self.live,),
            ).fetchall()
        now = self.store.now()
        for account_id, raw, monthly_next, paid in accounts:
            rule = AutoRule.model_validate_json(raw)
            if (monthly_next and int(monthly_next) <= now) or (rule.below is not None and int(paid) < rule.below):
                self._open_charge(int(account_id))

    def _open_charge(self, account_id: int) -> None:
        """Decides again inside one write transaction, and writes the charge down before Stripe hears of it."""
        now = self.store.now()
        month, month_end = window_bounds(now, MONTH)
        capped = False
        with self.store.database.begin(True) as con:
            row = con.execute(
                "SELECT c.rule, c.monthly_next, k.balance_micro - k.trial_micro, c.customer, c.card, c.wallet_id, c.capped_month"
                " FROM card_accounts c JOIN keys k ON k.id = c.wallet_id"
                " WHERE c.account_id = ? AND c.live = ? AND c.rule IS NOT NULL AND c.paused IS NULL AND c.card IS NOT NULL",
                (account_id, self.live),
            ).fetchone()
            waiting = con.execute(
                "SELECT 1 FROM card_payments WHERE account_id = ? AND live = ? AND status = 'charging'", (account_id, self.live)
            ).fetchone()
            if row is None or waiting is not None:
                return
            rule, monthly_next, paid = AutoRule.model_validate_json(row[0]), row[1], int(row[2])
            charged = self._charged_in(con, account_id)
            if rule.monthly is not None and monthly_next and int(monthly_next) <= now:
                kind, amount, kept = "monthly", rule.monthly, 0
                con.execute(
                    "UPDATE card_accounts SET monthly_next = ? WHERE account_id = ? AND live = ?",
                    (month_later(max(int(monthly_next), now - 27 * DAY)), account_id, self.live),
                )
            elif rule.below is not None and rule.topup is not None and paid < rule.below:
                kind, amount = "topup", rule.topup
                # Top-ups leave room for a monthly credit still to come this month.
                kept = rule.monthly if rule.monthly is not None and monthly_next and int(monthly_next) < month_end else 0
            else:
                return
            if charged + amount + kept > rule.monthly_max:
                capped = row[6] != month
                con.execute("UPDATE card_accounts SET capped_month = ? WHERE account_id = ? AND live = ?", (month, account_id, self.live))
            else:
                con.execute(
                    "INSERT INTO card_payments (id, account_id, live, wallet_id, kind, amount_micro, status, customer, card, created_at,"
                    " next_try) VALUES (?, ?, ?, ?, ?, ?, 'charging', ?, ?, ?, ?)",
                    ("pay_" + secrets.token_urlsafe(15), account_id, self.live, int(row[5]), kind, amount, row[3], row[4], now, now),
                )
        if capped:
            log(logger, "card_monthly_max", account_id=account_id, kind=kind)
            self._tell(
                account_id, "auto_capped", "Automatic top-ups reached your monthly maximum",
                f"The next automatic charge would pass your maximum of {dollars(rule.monthly_max)} a month, so it was not "
                f"made. Your card is charged automatically again next month. To add credit now or raise the maximum: {self.credit_url}",
            )  # fmt: skip

    def _charge(self, payment: Payment) -> None:
        try:
            if payment.intent is None and self.store.now() > payment.created_at:
                # Not the first attempt, so an earlier one may have got through without an answer.
                recent = self.stripe.get("/v1/payment_intents", {"customer": str(payment.customer), "limit": "100"})
                intent = next((i for i in recent.get("data", []) if _payment_id(i) == payment.id), None)
            else:
                intent = self.stripe.get(f"/v1/payment_intents/{payment.intent}") if payment.intent else None
            if intent is None:
                if self.store.now() - payment.created_at > GIVE_UP_SECONDS:
                    self._stop(payment, "unclear", "payment_unclear")
                    return
                form = {
                    "amount": str(payment.amount // CENT), "currency": "usd", "customer": str(payment.customer),
                    "payment_method": str(payment.card), "payment_method_types[0]": "card", "off_session": "true", "confirm": "true",
                    "description": "Impolite API credit", "metadata[payment_id]": payment.id,
                }  # fmt: skip
                intent = self.stripe.post("/v1/payment_intents", form, payment.id)
        except StripeRefused as refused:
            self._stop(payment, "failed", "card_declined" if refused.card else "charge_refused", refused.code)
            return
        except StripeUnclear as unclear:
            log(logger, "card_charge_unanswered", payment_id=payment.id, reason=str(unclear))
            if self.store.now() - payment.created_at > GIVE_UP_SECONDS:
                self._stop(payment, "unclear", "payment_unclear")
            return
        with self.store.database.begin(True) as con:
            con.execute("UPDATE card_payments SET intent = ? WHERE id = ?", (str(intent["id"]), payment.id))
        if intent.get("status") == "succeeded":
            self._intent_paid(intent)
        elif intent.get("status") != "processing":
            self._stop(payment, "failed", "card_declined", str(intent.get("status")))

    def _stop(self, payment: Payment, status: str, reason: str, code: str = "") -> None:
        """The charge did not go through (or nobody can say): no more automatic charges until the customer acts."""
        with self.store.database.begin(True) as con:
            changed = con.execute(
                "UPDATE card_payments SET status = ? WHERE id = ? AND status = 'charging'", (status, payment.id)
            ).rowcount
            if changed:
                con.execute(
                    "UPDATE card_accounts SET paused = ? WHERE account_id = ? AND live = ? AND rule IS NOT NULL",
                    (reason, payment.account_id, self.live),
                )
        if not changed:
            return
        log(logger, "card_charge_stopped", payment_id=payment.id, account_id=payment.account_id, status=status, reason=reason, code=code)
        said = (
            "We could not confirm whether the charge went through. If it did, the credit is added as soon as we know."
            if status == "unclear" else "Nothing was charged."
        )  # fmt: skip
        self._tell(
            payment.account_id, "auto_failed", "Your automatic top-up did not go through",
            f"Charging your saved card {dollars(payment.amount)} did not work. {said} Automatic charges are paused. "
            f"To add credit or use another card: {self.credit_url}",
        )  # fmt: skip

    def _check_session(self, payment: Payment, last: bool = False) -> None:
        if payment.session is None:
            if last:
                self._set_status(payment.id, "open", "expired")
            return
        try:
            self._session_is(self.stripe.get(f"/v1/checkout/sessions/{payment.session}"))
        except (StripeRefused, StripeUnclear) as error:
            log(logger, "card_session_unanswered", payment_id=payment.id, reason=str(error))
            if last and isinstance(error, StripeRefused):
                self._set_status(payment.id, "open", "expired")

    def _save_card(self, payment: Payment) -> None:
        """After a payment that came with a rule: the card it was made with, and the rule, are kept."""
        try:
            intent = self.stripe.get(f"/v1/payment_intents/{payment.intent}", {"expand[]": "payment_method"})
        except (StripeRefused, StripeUnclear) as error:
            log(logger, "card_not_saved_yet", payment_id=payment.id, reason=str(error))
            return
        method = intent.get("payment_method")
        card = method.get("card") if isinstance(method, dict) else None
        with self.store.database.begin(True) as con:
            row = con.execute("SELECT rule, card_due FROM card_payments WHERE id = ?", (payment.id,)).fetchone()
            if not row[1] or not row[0]:
                return  # the customer removed the card meanwhile
            con.execute("UPDATE card_payments SET card_due = 0 WHERE id = ?", (payment.id,))
            if not isinstance(method, dict) or not isinstance(card, dict) or not intent.get("customer"):
                log(logger, "card_not_saved", payment_id=payment.id)
                return
            before = con.execute(
                "SELECT rule, monthly_next FROM card_accounts WHERE account_id = ? AND live = ?", (payment.account_id, self.live)
            ).fetchone()
            con.execute(
                "UPDATE card_accounts SET customer = ?, card = ?, brand = ?, last4 = ? WHERE account_id = ? AND live = ?",
                (str(intent["customer"]), str(method["id"]), str(card.get("brand") or ""), str(card.get("last4") or ""),
                 payment.account_id, self.live),
            )  # fmt: skip
            self._write_rule_in(con, payment.account_id, AutoRule.model_validate_json(row[0]), before[0], before[1])
        log(logger, "card_saved", account_id=payment.account_id, payment_id=payment.id)

    def _tell(self, account_id: int, kind: str, subject: str, text: str) -> None:
        address = contact_of(self.store, account_id)
        if address is None:
            return
        try:
            self.mailer.send(Message(address, subject, text, kind))
        except MailError:
            log(logger, "notice_not_sent", account_id=account_id, kind=kind)

    def watch_in_thread(self, seconds: float) -> threading.Event:
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(seconds):
                try:
                    self.tick()
                except Exception:
                    logger.exception("the card payment timer failed")

        threading.Thread(target=loop, daemon=True, name="card-payments").start()
        return stop


def dollars(micro: int) -> str:
    """Every amount here is whole dollars."""
    return f"${micro // MICRO:,}"


def _payment_id(thing: Mapping[str, Any]) -> str:
    metadata = thing.get("metadata")
    return str(metadata.get("payment_id") or "") if isinstance(metadata, dict) else ""


def consent(rule: AutoRule) -> str:
    """What the customer agrees to, shown on Stripe's page above the pay button."""
    parts = []
    if rule.topup is not None and rule.below is not None:
        parts.append(f"{dollars(rule.topup)} whenever your paid credit falls below {dollars(rule.below)}")
    if rule.monthly is not None:
        parts.append(f"{dollars(rule.monthly)} every month")
    return (
        f"You allow Impolite to save this card and charge it {' and '.join(parts)}, at most {dollars(rule.monthly_max)} "
        "a calendar month. You can stop this at any time on your Credit page."
    )


def add_card_routes(
    app: FastAPI, *, cards: CardPayments | None, require_account: Callable[..., KeyRow], settings: CardSettings
) -> None:  # fmt: skip
    Account = Annotated[KeyRow, Depends(require_account)]

    def usable(key: KeyRow) -> tuple[CardPayments, int]:
        if key.account_id is None:
            raise ApiError(409, "no_account", "this key was made by the operator and belongs to no account")
        if cards is None or not cards.allowed(key.account_id):
            raise ApiError(404, "card_payments_off", "card payments are not available for this account")
        return cards, key.account_id

    def signed_in(request: Request) -> None:
        """An API key sits in programs and logs, so it may open a payment page but never charge a saved card."""
        if getattr(request.state, "session", None) is None:
            raise ApiError(403, "sign_in_needed", "sign in on the website to change automatic charges or the saved card")

    @app.get("/v1/credit", response_model=CreditOut)
    def credit(key: Account) -> dict[str, Any]:
        """Paying by card: what this account can do, its saved card, automatic charges and payments. API key or session."""
        if cards is None or not cards.allowed(key.account_id):
            return {
                "enabled": False, "test_mode": False, "minimum": settings.minimum_micro, "maximum": settings.maximum_micro,
                "card": None, "auto": None, "monthly_next": None, "paused": None, "auto_charged_this_month": 0, "payments": [],
            }  # fmt: skip
        return cards.overview(key)

    @app.post("/v1/credit/checkout", status_code=201, response_model=CheckoutOut)
    def checkout(request: Request, body: CheckoutIn, key: Account) -> dict[str, Any]:
        """Opens a Stripe payment page for credit. An agent can call this with its API key and hand the URL to a
        person; a rule for automatic charges needs a signed-in session."""
        found, _ = usable(key)
        if body.auto is not None:
            signed_in(request)
        return found.checkout(key, body.amount, body.auto)

    @app.get("/v1/credit/payments/{payment_id}", response_model=PaymentOut)
    def payment(payment_id: str, key: Account) -> dict[str, Any]:
        """One payment of this account. `paid` means its credit is on the account."""
        found, account_id = usable(key)
        return found.look(account_id, payment_id).shown()

    @app.post("/v1/credit/auto", response_model=CreditOut)
    def set_auto(request: Request, body: AutoRule, key: Account) -> dict[str, Any]:
        """Sets, changes or resumes automatic charges to the saved card (signed-in session only)."""
        found, account_id = usable(key)
        signed_in(request)
        found.set_rule(account_id, body)
        return found.overview(key)

    @app.delete("/v1/credit/auto", response_model=CreditOut)
    def stop_auto(request: Request, key: Account) -> dict[str, Any]:
        """Stops automatic charges; the card stays saved (signed-in session only)."""
        found, account_id = usable(key)
        signed_in(request)
        found.set_rule(account_id, None)
        return found.overview(key)

    @app.delete("/v1/credit/card", response_model=CreditOut)
    def delete_card(request: Request, key: Account) -> dict[str, Any]:
        """Removes the saved card and stops automatic charges (signed-in session only)."""
        found, account_id = usable(key)
        signed_in(request)
        found.forget_card(account_id)
        return found.overview(key)

    if cards is None:
        return

    @app.post("/v1/stripe/webhook", include_in_schema=False)
    async def stripe_webhook(request: Request) -> dict[str, bool]:
        """Stripe's events. No rate limit by address: they all come from Stripe, and an unsigned one is refused."""
        payload = await request.body()
        await run_in_threadpool(cards.webhook, payload, request.headers.get("stripe-signature", ""))
        return {"received": True}
