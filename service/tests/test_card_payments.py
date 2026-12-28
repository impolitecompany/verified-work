"""Card payments against a scripted Stripe. No network, no real key."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from account_harness import SAME_SITE, World, build, dev_signup

from vw_service.card_payments import GIVE_UP_SECONDS, RETRY_SECONDS, month_later
from vw_service.config import MICRO, CardSettings, ConfigError, Settings
from vw_service.store import DAY
from vw_service.stripe_api import verified_event

SITE = "https://site.test"
SECRET = "whsec_test"
TOPUP = {"below": 5 * MICRO, "topup": 20 * MICRO, "monthly_max": 50 * MICRO}


class FakeStripe:
    """Keeps what it was asked, answers a repeated idempotency key with the first answer, and can fail on demand."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.intents: dict[str, dict[str, Any]] = {}
        self.answers: dict[str, httpx.Response] = {}
        self.posts: list[tuple[str, dict[str, str]]] = []
        self.declines = ""
        self.lost = 0  # this many next charges are made, and their answer is lost
        self.down = False
        self.unlisted = False  # a new charge is not in the list of charges yet

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk_test_key" and request.headers["stripe-version"]
        if self.down:
            raise httpx.ConnectTimeout("slow", request=request)
        path, form = request.url.path, dict(parse_qsl(request.content.decode()))
        if request.method == "GET":
            return self.read(path, dict(request.url.params))
        key = request.headers["idempotency-key"]
        self.posts.append((path, form))
        if key not in self.answers:
            self.answers[key] = self.write(path, form)
        if path == "/v1/payment_intents" and self.lost:
            self.lost -= 1
            raise httpx.ReadTimeout("lost", request=request)
        return self.answers[key]

    def write(self, path: str, form: dict[str, str]) -> httpx.Response:
        if path == "/v1/checkout/sessions":
            name = f"cs_{len(self.sessions)}"
            self.sessions[name] = {
                "id": name, "url": f"https://checkout.test/{name}", "expires_at": int(form["expires_at"]), "status": "open",
                "payment_status": "unpaid", "amount_total": int(form["line_items[0][price_data][unit_amount]"]), "currency": "usd",
                "customer": form.get("customer"), "payment_intent": None, "metadata": {"payment_id": form["metadata[payment_id]"]},
            }  # fmt: skip
            return httpx.Response(200, json=self.sessions[name])
        if path == "/v1/payment_intents":
            assert form["off_session"] == form["confirm"] == "true"
            if self.declines:
                return httpx.Response(402, json={"error": {"type": "card_error", "code": self.declines}})
            return httpx.Response(200, json=self.intent(int(form["amount"]), form["customer"], form["metadata[payment_id]"]))
        assert path.endswith("/detach")
        return httpx.Response(200, json={})

    def intent(self, cents: int, customer: str, payment_id: str) -> dict[str, Any]:
        name = f"pi_{len(self.intents)}"
        self.intents[name] = {
            "id": name, "status": "succeeded", "amount_received": cents, "currency": "usd", "customer": customer,
            "metadata": {"payment_id": payment_id}, "payment_method": {"id": "pm_1", "card": {"brand": "visa", "last4": "4242"}},
        }  # fmt: skip
        return self.intents[name]

    def read(self, path: str, query: dict[str, str]) -> httpx.Response:
        kind, _, name = path.removeprefix("/v1/").rpartition("/")
        if path == "/v1/payment_intents":
            listed = [i for i in self.intents.values() if i["customer"] == query["customer"] and not self.unlisted]
            return httpx.Response(200, json={"data": listed})
        return httpx.Response(200, json=(self.sessions if "sessions" in kind else self.intents)[name])

    def charges(self) -> list[dict[str, str]]:
        return [form for path, form in self.posts if path == "/v1/payment_intents"]

    def pay(self, session: str) -> dict[str, Any]:
        """The customer pays on Stripe's page."""
        found = self.sessions[session]
        customer = found["customer"] or "cus_1"
        intent = self.intent(found["amount_total"], customer, found["metadata"]["payment_id"])
        found.update(status="complete", payment_status="paid", customer=customer, payment_intent=intent["id"])
        return found


class Shop:
    """One signed-in customer of a service that takes test cards."""

    def __init__(self, tmp_path: Path, **cards: Any) -> None:
        self.stripe = FakeStripe()
        settings = CardSettings(**({"mode": "test", "test_accounts": (1,), "watch_seconds": 0} | cards))
        self.world: World = build(
            tmp_path, signup=dev_signup(per_ip_per_day=50, frontend_url=SITE, trial_credit_micro=MICRO),
            stripe=httpx.MockTransport(self.stripe), cards=settings,
        )  # fmt: skip
        self.account = self.world.sign_up("ada@example.com")
        self.auth, self.key = self.account["auth"], self.account["key_id"]
        self.browser = {"X-CSRF-Token": self.account["csrf_token"], **SAME_SITE}
        self.tick = self.world.app.state.cards.tick

    @property
    def paid(self) -> int:
        row = self.world.store.get_key(self.key)
        assert row is not None
        return row.paid_micro

    def checkout(self, dollars: int = 20, auto: dict[str, int] | None = None, headers: Any = None) -> httpx.Response:
        body: dict[str, Any] = {"amount": dollars * MICRO} | ({"auto": auto} if auto else {})
        answer: httpx.Response = self.world.client.post("/v1/credit/checkout", json=body, headers=headers or self.browser)
        return answer

    def event(self, kind: str, thing: dict[str, Any], *, secret: str = SECRET, live: bool = False, age: int = 0) -> int:
        payload = json.dumps({"id": "evt_1", "type": kind, "livemode": live, "data": {"object": thing}}).encode()
        at = self.world.store.now() - age
        signed = hmac.new(secret.encode(), f"{at}.".encode() + payload, hashlib.sha256).hexdigest()
        sent = self.world.client.post("/v1/stripe/webhook", content=payload, headers={"Stripe-Signature": f"t={at},v1={signed},v0=no"})
        return int(sent.status_code)

    def buy(self, dollars: int = 20, auto: dict[str, int] | None = None) -> str:
        opened = self.checkout(dollars, auto)
        assert opened.status_code == 201, opened.text
        assert self.event("checkout.session.completed", self.stripe.pay(f"cs_{len(self.stripe.sessions) - 1}")) == 200
        self.tick()
        self.world.advance(1)
        payment_id: str = opened.json()["payment_id"]
        return payment_id

    def credit(self) -> dict[str, Any]:
        answer: dict[str, Any] = self.world.client.get("/v1/credit", headers=self.auth).json()
        return answer

    def spend(self, dollars: int) -> None:
        assert self.world.store.debit(self.key, dollars * MICRO, "test", trial_daily_cap_micro=0)

    def mails(self, kind: str) -> int:
        return sum(m.kind == kind for m in self.world.mailer.sent)


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Shop:
    monkeypatch.setenv("VW_STRIPE_SECRET_KEY", "sk_test_key")
    monkeypatch.setenv("VW_STRIPE_WEBHOOK_SECRET", SECRET)
    return Shop(tmp_path)


def test_a_payment_becomes_credit_once_and_only_on_stripes_word(shop: Shop) -> None:
    opened = shop.checkout(headers=shop.auth)  # an agent's key may open the page for a person
    assert opened.status_code == 201 and opened.json()["url"] == "https://checkout.test/cs_0"
    form = shop.stripe.posts[0][1]
    assert form["line_items[0][price_data][unit_amount]"] == "2000" and form["customer_email"] == "ada@example.com"
    assert form["success_url"] == f"{SITE}/app/credit?payment={opened.json()['payment_id']}"
    assert "payment_intent_data[setup_future_usage]" not in form
    look = f"/v1/credit/payments/{opened.json()['payment_id']}"
    assert shop.world.client.get(look, headers=shop.auth).json()["status"] == "open" and shop.paid == 0
    session = shop.stripe.pay("cs_0")
    done = "checkout.session.completed"
    assert shop.event(done, session, secret="whsec_other") == 400
    assert shop.event(done, session, age=301) == 400
    assert shop.event(done, session, live=True) == 200  # a live event says nothing about a test payment
    assert shop.event(done, session | {"payment_status": "unpaid"}) == 200
    assert shop.paid == 0
    for _ in range(2):
        assert shop.event(done, session) == 200
        assert shop.event("payment_intent.succeeded", shop.stripe.intents["pi_0"]) == 200
    assert shop.paid == 20 * MICRO
    assert shop.world.client.get(look, headers=shop.auth).json()["status"] == "paid"
    shop.tick()
    assert shop.credit()["card"] is None and shop.credit()["auto"] is None
    assert shop.checkout().status_code == 201 and shop.stripe.posts[-1][1]["customer"] == "cus_1"


def test_a_customer_who_waits_gets_the_credit_when_the_webhook_is_missing(shop: Shop) -> None:
    payment_id = shop.checkout().json()["payment_id"]
    shop.stripe.pay("cs_0")
    assert shop.world.client.get(f"/v1/credit/payments/{payment_id}", headers=shop.browser).json()["status"] == "paid"
    # And one who closed the browser gets it from the timer.
    shop.checkout()
    shop.stripe.pay("cs_1")
    shop.world.advance(DAY + 3601)
    shop.tick()
    assert shop.paid == 40 * MICRO


def test_the_wrong_amount_or_currency_adds_nothing(shop: Shop) -> None:
    shop.checkout()
    session = shop.stripe.pay("cs_0")
    for wrong in ({"amount_total": 2001}, {"currency": "eur"}, {"amount_total": None}, {"metadata": {}}, {"payment_intent": None}):
        assert shop.event("checkout.session.completed", session | wrong) == 200
    assert shop.paid == 0


@pytest.mark.parametrize("amount", [9 * MICRO, 501 * MICRO, 20 * MICRO + 1, 0, -20 * MICRO])
def test_amounts_are_whole_dollars_within_the_limits(shop: Shop, amount: int) -> None:
    refused = shop.world.client.post("/v1/credit/checkout", json={"amount": amount}, headers=shop.auth)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "bad_amount" and not shop.stripe.posts


def test_only_listed_accounts_pay_with_test_cards_and_payments_are_private(shop: Shop) -> None:
    payment_id = shop.checkout().json()["payment_id"]
    other = shop.world.sign_up("eve@example.com")["auth"]
    shop.world.client.cookies.clear()
    assert shop.world.client.get("/v1/credit", headers=other).json()["enabled"] is False
    assert shop.checkout(headers=other).json()["error"]["code"] == "card_payments_off"
    shop.world.app.state.cards.settings = CardSettings(mode="test", test_accounts=(1, 2))
    assert shop.world.client.get(f"/v1/credit/payments/{payment_id}", headers=other).status_code == 404
    _, operator = shop.world.operator_key()
    assert shop.checkout(headers=operator).json()["error"]["code"] == "no_account"


def test_an_api_key_cannot_touch_the_saved_card(shop: Shop) -> None:
    client = shop.world.client
    assert shop.checkout(auto=TOPUP, headers=shop.auth).json()["error"]["code"] == "sign_in_needed"
    assert client.post("/v1/credit/auto", json=TOPUP, headers=shop.auth).status_code == 403
    assert client.delete("/v1/credit/auto", headers=shop.auth).status_code == 403
    assert client.delete("/v1/credit/card", headers=shop.auth).status_code == 403
    assert client.post("/v1/credit/auto", json=TOPUP, headers=SAME_SITE).json()["error"]["code"] == "csrf_token_missing"
    assert client.post("/v1/credit/auto", json=TOPUP, headers=shop.browser).json()["error"]["code"] == "no_saved_card"


def test_credit_tops_itself_up_until_the_monthly_maximum(shop: Shop) -> None:
    shop.buy(20, TOPUP)
    form = shop.stripe.posts[0][1]
    assert form["payment_intent_data[setup_future_usage]"] == "off_session"
    assert "$20 whenever your paid credit falls below $5, at most $50" in form["custom_text[submit][message]"]
    state = shop.credit()
    assert state["card"] == {"brand": "visa", "last4": "4242"} and state["auto"] == TOPUP | {"monthly": None}
    shop.tick()
    assert not shop.stripe.charges()  # 20 is not below 5
    for charged in (20, 40, 40, 40):  # a third top-up would pass the maximum of 50
        if shop.paid:
            shop.spend(shop.paid // MICRO)
        shop.tick()
        assert shop.credit()["auto_charged_this_month"] == charged * MICRO
    assert len(shop.stripe.charges()) == 2 and shop.mails("auto_charged") == 2 and shop.mails("auto_capped") == 1
    assert shop.paid == 0
    shop.world.advance(31 * DAY)
    shop.tick()
    assert shop.credit()["auto_charged_this_month"] == 20 * MICRO


@pytest.mark.parametrize("unlisted", [False, True])
def test_a_lost_answer_never_charges_twice(shop: Shop, unlisted: bool) -> None:
    shop.stripe.unlisted = unlisted
    shop.buy(20, TOPUP)
    shop.spend(16)
    shop.stripe.lost = 1
    shop.tick()
    assert shop.paid == 4 * MICRO and shop.credit()["payments"][0]["status"] == "charging"
    shop.tick()  # not due again yet, and nothing else is opened beside it
    assert len(shop.stripe.charges()) == 1
    shop.world.advance(RETRY_SECONDS)
    shop.tick()
    assert shop.paid == 24 * MICRO and len(shop.stripe.intents) == 2
    # Found in the list, it is not asked for again; not listed yet, the same key gets the first answer.
    assert len(shop.stripe.charges()) == (2 if unlisted else 1)
    assert shop.event("payment_intent.succeeded", shop.stripe.intents["pi_1"]) == 200 and shop.paid == 24 * MICRO


def test_an_unanswered_charge_is_given_up_before_its_key_expires(shop: Shop) -> None:
    shop.buy(20, TOPUP)
    shop.spend(16)
    shop.stripe.down = True
    shop.tick()
    shop.world.advance(GIVE_UP_SECONDS + 1)
    shop.tick()
    assert shop.credit()["paused"] == "payment_unclear" and shop.credit()["payments"][0]["status"] == "unclear"
    assert shop.credit()["auto_charged_this_month"] == 20 * MICRO  # it may have happened, so it counts
    shop.stripe.down = False
    shop.world.advance(RETRY_SECONDS)
    shop.tick()
    assert not shop.stripe.charges()
    late = shop.stripe.intent(2000, "cus_1", shop.credit()["payments"][0]["payment_id"])
    assert shop.event("payment_intent.succeeded", late) == 200 and shop.paid == 24 * MICRO


def test_a_declined_card_pauses_until_the_customer_saves_the_rule_again(shop: Shop) -> None:
    shop.buy(20, TOPUP)
    shop.spend(16)
    shop.stripe.declines = "insufficient_funds"
    for _ in range(3):
        shop.tick()
        shop.world.advance(RETRY_SECONDS)
    assert len(shop.stripe.charges()) == 1 and shop.credit()["paused"] == "card_declined" and shop.mails("auto_failed") == 1
    assert shop.credit()["auto_charged_this_month"] == 0
    shop.stripe.declines = ""
    assert shop.world.client.post("/v1/credit/auto", json=TOPUP, headers=shop.browser).json()["paused"] is None
    shop.tick()
    assert shop.paid == 24 * MICRO


def test_a_monthly_credit_is_bought_once_a_month_and_top_ups_leave_room_for_it(shop: Shop) -> None:
    shop.buy(20, {"monthly": 30 * MICRO, "below": 5 * MICRO, "topup": 10 * MICRO, "monthly_max": 45 * MICRO})
    due = shop.credit()["monthly_next"]
    assert due == month_later(shop.world.store.now() - 1) and not shop.stripe.charges()

    def use_everything() -> None:
        for _ in range(3):
            if shop.paid:
                shop.spend(shop.paid // MICRO)
            shop.tick()

    shop.world.clock[0] = 1_801_440_000.0  # 1 February, two weeks before the monthly credit
    use_everything()
    assert [f["amount"] for f in shop.stripe.charges()] == ["1000"]  # a second one would leave no room for the 30
    shop.world.clock[0] = due + 1.0
    use_everything()
    assert [f["amount"] for f in shop.stripe.charges()] == ["1000", "3000"]
    assert shop.credit()["monthly_next"] == month_later(due) and shop.credit()["auto_charged_this_month"] == 40 * MICRO


def test_stopping_and_removing_the_card_end_automatic_charges(shop: Shop) -> None:
    shop.buy(20, TOPUP)
    stopped = shop.world.client.delete("/v1/credit/auto", headers=shop.browser).json()
    assert stopped["auto"] is None and stopped["card"]
    shop.spend(20)
    shop.tick()
    assert shop.world.client.post("/v1/credit/auto", json=TOPUP, headers=shop.browser).status_code == 200
    # Removed after a payment whose card was not saved yet: it must not come back.
    shop.checkout(20, TOPUP)
    assert shop.event("checkout.session.completed", shop.stripe.pay("cs_1")) == 200
    assert shop.world.client.delete("/v1/credit/card", headers=shop.browser).json()["card"] is None
    shop.spend(20)
    shop.tick()
    assert shop.credit()["card"] is None and not shop.stripe.charges()
    assert shop.stripe.posts[-1][0] == "/v1/payment_methods/pm_1/detach"


@pytest.mark.parametrize("rule", [
    {"monthly_max": 50 * MICRO}, {"below": 5 * MICRO, "monthly_max": 50 * MICRO}, TOPUP | {"monthly_max": 19 * MICRO},
    TOPUP | {"topup": 5 * MICRO}, TOPUP | {"below": 0}, TOPUP | {"monthly_max": 2001 * MICRO}, TOPUP | {"monthly": 40 * MICRO},
])  # fmt: skip
def test_a_rule_that_makes_no_sense_is_refused(shop: Shop, rule: dict[str, int]) -> None:
    assert shop.checkout(20, rule).status_code == 422 and not shop.stripe.posts


def test_a_refund_takes_unused_credit_back_and_never_trial_credit(shop: Shop) -> None:
    payment_id = shop.buy(20)
    charge = {"payment_intent": "pi_0", "metadata": {"payment_id": payment_id}}
    for _ in range(2):
        assert shop.event("charge.refunded", charge | {"amount_refunded": 500}) == 200
    assert shop.paid == 15 * MICRO
    shop.spend(12)
    assert shop.event("charge.refunded", charge | {"amount_refunded": 2000}) == 200
    row = shop.world.store.get_key(shop.key)
    assert row and row.paid_micro == 0 and row.trial_micro == MICRO
    assert shop.credit()["payments"][0]["refunded"] == 20 * MICRO
    assert shop.world.store.spent_since(shop.key, 0)[0] == 12 * MICRO
    # A refund that arrives before its payment is asked for again.
    later = shop.checkout().json()["payment_id"]
    early = {"payment_intent": "pi_1", "metadata": {"payment_id": later}, "amount_refunded": 100}
    assert shop.event("charge.refunded", early) == 409


def test_a_dispute_takes_the_credit_and_a_won_one_returns_it(shop: Shop) -> None:
    shop.buy(20, TOPUP)
    dispute = {"id": "dp_1", "payment_intent": "pi_0", "amount": 2000, "status": "needs_response"}
    for _ in range(2):
        assert shop.event("charge.dispute.created", dispute) == 200
    assert shop.paid == 0 and shop.credit()["paused"] == "payment_disputed"
    shop.tick()
    assert not shop.stripe.charges()
    for _ in range(2):
        assert shop.event("charge.dispute.closed", dispute | {"status": "won"}) == 200
    assert shop.paid == 20 * MICRO
    assert shop.event("charge.dispute.closed", dispute | {"id": "dp_2", "status": "lost"}) == 200 and shop.paid == 0


def test_refunds_and_disputes_never_take_more_than_the_payment_added(shop: Shop) -> None:
    first = shop.buy(20)
    shop.buy(30)
    refund = {"payment_intent": "pi_0", "metadata": {"payment_id": first}}
    dispute = {"id": "dp_1", "payment_intent": "pi_0", "amount": 2000, "status": "needs_response"}
    assert shop.event("charge.refunded", refund | {"amount_refunded": 500}) == 200 and shop.paid == 45 * MICRO
    assert shop.event("charge.dispute.created", dispute) == 200 and shop.paid == 30 * MICRO
    assert shop.event("charge.dispute.created", dispute | {"id": "dp_2"}) == 200 and shop.paid == 30 * MICRO
    # Refunded in full while disputed: nothing more to take, and winning the dispute gives nothing back.
    assert shop.event("charge.refunded", refund | {"amount_refunded": 2000}) == 200 and shop.paid == 30 * MICRO
    assert shop.event("charge.dispute.closed", dispute | {"status": "won"}) == 200 and shop.paid == 30 * MICRO


def test_a_full_refund_then_a_dispute_takes_the_credit_once(shop: Shop) -> None:
    first = shop.buy(20)
    shop.buy(30)
    charge = {"payment_intent": "pi_0", "metadata": {"payment_id": first}, "amount_refunded": 2000}
    assert shop.event("charge.refunded", charge) == 200 and shop.paid == 30 * MICRO
    dispute = {"id": "dp_1", "payment_intent": "pi_0", "amount": 2000, "status": "needs_response"}
    assert shop.event("charge.dispute.created", dispute) == 200 and shop.paid == 30 * MICRO
    assert shop.event("charge.dispute.closed", dispute | {"status": "won"}) == 200 and shop.paid == 30 * MICRO


def test_a_refund_of_spent_credit_takes_what_is_left_of_the_balance(shop: Shop) -> None:
    first = shop.buy(20)
    shop.spend(20)
    shop.buy(30)
    charge = {"payment_intent": "pi_0", "metadata": {"payment_id": first}, "amount_refunded": 2000}
    assert shop.event("charge.refunded", charge) == 200 and shop.paid == 10 * MICRO


def test_a_dispute_before_its_payment_is_confirmed_is_asked_for_again(shop: Shop) -> None:
    opened = shop.checkout().json()["payment_id"]
    session = shop.stripe.pay("cs_0")
    dispute = {"id": "dp_1", "payment_intent": session["payment_intent"], "amount": 2000, "status": "needs_response"}
    shop.stripe.down = True
    assert shop.event("charge.dispute.created", dispute) == 503
    shop.stripe.down = False
    assert shop.event("charge.dispute.created", dispute) == 409
    assert shop.event("checkout.session.completed", session) == 200 and shop.paid == 20 * MICRO
    assert shop.event("charge.dispute.created", dispute) == 200 and shop.paid == 0
    # Somebody else's payment on the same Stripe account is acknowledged and changes nothing.
    other = shop.stripe.intent(500, "cus_9", "pay_unknown")["id"]
    assert shop.event("charge.dispute.created", dispute | {"id": "dp_2", "payment_intent": other}) == 200
    assert shop.credit()["payments"][0]["payment_id"] == opened


def test_stripe_being_down_says_so_and_leaves_nothing_open(shop: Shop) -> None:
    shop.stripe.down = True
    assert shop.checkout().json()["error"]["code"] == "card_payments_unavailable"
    assert shop.credit()["payments"][0]["status"] == "failed"


def test_it_refuses_to_start_half_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VW_STRIPE_WEBHOOK_SECRET", SECRET)
    for mode, key in (("test", ""), ("test", "sk_live_x"), ("live", "sk_test_x")):
        monkeypatch.setenv("VW_STRIPE_SECRET_KEY", key)
        with pytest.raises(ConfigError, match="VW_STRIPE_SECRET_KEY"):
            Shop(tmp_path, mode=mode)
    monkeypatch.setenv("VW_STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("VW_STRIPE_WEBHOOK_SECRET", "")
    with pytest.raises(ConfigError, match="WEBHOOK"):
        Shop(tmp_path)


def test_without_card_payments_nothing_is_offered(tmp_path: Path) -> None:
    assert Settings.from_env({}).cards.mode == "off"
    listed = Settings.from_env({"VW_CARD_PAYMENTS": "test", "VW_CARD_TEST_ACCOUNTS": "1, 7"}).cards
    assert listed.test_accounts == (1, 7)
    world = build(tmp_path)
    auth = world.sign_up("ada@example.com")["auth"]
    assert world.client.get("/v1/credit", headers=auth).json()["enabled"] is False
    assert world.client.post("/v1/credit/checkout", json={"amount": 20 * MICRO}, headers=auth).status_code == 404
    assert world.client.post("/v1/stripe/webhook", content=b"{}").status_code == 404


def test_signatures_and_months() -> None:
    body = b'{"type":"x"}'
    good = hmac.new(b"whsec_a", b"1000." + body, hashlib.sha256).hexdigest()
    assert verified_event(body, f"t=1000,v1=bad,v1={good}", "whsec_a", 1000) == {"type": "x"}
    for header in ("", "t=1000", f"v1={good}", f"t=1001,v1={good}", f"t=1000,v0={good}", f"t=x,v1={good}"):
        assert verified_event(body, header, "whsec_a", 1000) is None
    assert verified_event(body, f"t=1000,v1={good}", "", 1000) is None
    assert verified_event(body + b" ", f"t=1000,v1={good}", "whsec_a", 1000) is None
    assert month_later(1_801_353_600) == 1_803_772_800  # 31 January to 28 February 2027
