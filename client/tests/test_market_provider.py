"""Standing bids, the reference provider, and buying answers over MPP with every payment mocked.

No test here touches the network: provider servers are called through Starlette's test client and
MPP services are an `httpx.MockTransport` that issues a 402 challenge, checks the credential and
returns a receipt, as a real service does.
"""

from __future__ import annotations

import base64
import dataclasses
import json
from fractions import Fraction
from typing import Any

import httpx
import pytest
from eth_abi.abi import decode
from mpp import Challenge, Credential
from mpp.client import ClientMethod
from mpp.methods import Method
from pydantic import BaseModel, ConfigDict
from starlette.testclient import TestClient

from vw_client.bids import BidPolicy, StandingBid, gross_up
from vw_client.canonical import answer_hash, keccak256, task_class_id
from vw_client.mpp_access import OUSD, MppAccess, SpendLedger, SpendLimits, SpendRefused, UpstreamService
from vw_client.provider_protocol import CommitReply, ProtocolError, ProviderClient, Quote, Registration
from vw_client.provider_server import (
    JobCheck,
    Limits,
    ModelFailure,
    ModelReply,
    OpenAICompatibleAccess,
    ProviderError,
    ProviderNode,
    RecordedAccess,
    WatchAlert,
    create_provider_app,
)
from vw_client.settlement import (
    JobAuthorization,
    Outcome,
    Reason,
    Settlement,
    Signer,
    commit_hash,
    to_hex,
    valid_signature,
)
from vw_client.settlement_backend import (
    POST_REVEAL,
    POST_REVEAL_TYPES,
    POST_TRUSTED_ANSWER,
    POST_TRUSTED_TYPES,
    MemorySettlement,
)

TOKEN = bytes.fromhex(OUSD[2:])
KEYS = {name: Signer(keccak256(f"provider-test-{name}".encode())) for name in ("caller", "a", "b", "trusted", "treasury", "x")}
ADDRESS = {name: signer.address for name, signer in KEYS.items()}
PROMPT = "What is 2+2?"


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ---- standing bids ------------------------------------------------------------------------


def test_gross_up_is_the_smallest_price_whose_net_covers_the_cost() -> None:
    for fee_bps in (0, 200, 2000):
        for net in (0, 1, 99, 100, 101, 12_345):
            price = gross_up(net, fee_bps)
            assert price - price * fee_bps // 20000 >= net
            assert price == 0 or (price - 1) - (price - 1) * fee_bps // 20000 < net


def test_bid_is_cost_over_pass_rate_plus_margin_and_never_under_the_floor() -> None:
    bid = StandingBid(200, initial_cost_nano=450_000, policy=BidPolicy(margin_bps=2000, prior_jobs=10, prior_pass_bps=7000))
    assert bid.expected_cost_nano("arith") == Fraction(450_000 * 10, 7)
    assert bid.floor("arith") == gross_up(643, 200) == 649
    assert bid.price("arith") == gross_up(772, 200) == 779
    # Each class has its own numbers.
    for _ in range(40):
        bid.observe_cost("arith", 300_000)
        bid.observe_outcome("arith", True)
        bid.observe_cost("trace", 600_000)
        bid.observe_outcome("trace", False)
    assert bid.mean_cost_nano("arith") == 300_000 and bid.pass_rate("arith") == Fraction(47, 50)
    assert bid.price("arith") < 779 < bid.price("trace")
    for task_class in ("arith", "trace", "unseen"):
        net = bid.floor(task_class) - bid.floor(task_class) * 200 // 20000
        assert net * 1_000 >= bid.expected_cost_nano(task_class)
        assert bid.price(task_class) >= bid.floor(task_class)


def test_bid_with_no_margin_sits_exactly_on_the_floor_and_the_window_forgets() -> None:
    bid = StandingBid(200, 100_000, BidPolicy(margin_bps=0, window=5, prior_jobs=1))
    assert bid.price("c") == bid.floor("c")
    for _ in range(5):
        bid.observe_cost("c", 1_000_000)
    for _ in range(5):
        bid.observe_cost("c", 10_000)
    assert bid.mean_cost_nano("c") == 10_000
    with pytest.raises(ValueError):
        BidPolicy(prior_pass_bps=0)
    with pytest.raises(ValueError):
        StandingBid(200, -1)


# ---- the reference provider ----------------------------------------------------------------


class Market:
    def __init__(self, answers: dict[str, str | None]) -> None:
        self.clock = Clock()
        self.backend = MemorySettlement(treasury=ADDRESS["treasury"], fee_bps=200, clock=self.clock)
        self.backend.set_token_allowed(TOKEN)
        self.backend.set_trusted_provider(ADDRESS["trusted"])
        self.backend.deposit(ADDRESS["caller"], TOKEN, 10_000_000)
        self.backend.lock(ADDRESS["caller"], TOKEN, int(self.clock()) + 20 * 86_400)
        self.domain = self.backend.domain
        self.access: dict[str, RecordedAccess] = {}
        self.nodes: dict[str, ProviderNode] = {}
        for name, text in answers.items():
            self.access[name] = RecordedAccess({} if text is None else {PROMPT: (text, 100_000)})
            self.nodes[name] = ProviderNode(
                signer=KEYS[name], domain=self.domain, token=TOKEN, task_classes=("arith",),
                roles=("trusted",) if name == "trusted" else ("low_cost",), family=name, access=self.access[name],
                bid=StandingBid(200, 100_000), clock=self.clock, outcome_source=self.backend.settled_event,
                funds_check=JobCheck(self.backend),
            )  # fmt: skip

    def authorization(self, nonce: int = 1, **changes: Any) -> tuple[JobAuthorization, bytes]:
        values: dict[str, Any] = {
            "caller": ADDRESS["caller"], "nonce": nonce, "token": TOKEN, "provider_a": ADDRESS["a"],
            "provider_b": ADDRESS["b"], "trusted_provider": ADDRESS["trusted"], "task_class": task_class_id("arith"),
            "spec_hash": keccak256(PROMPT.encode()), "max_price_a": 1_000, "max_price_b": 1_000,
            "max_price_trusted": 1_000, "max_fee_bps": 200, "budget": 5_000, "reveal_deadline": 1_300, "expiry": 2_000,
        }  # fmt: skip
        values.update(changes)
        auth = JobAuthorization(**values)
        return auth, KEYS["caller"].sign_digest(self.domain.digest(auth.job_key()))


def test_quote_and_registration_are_signed_and_not_valid_as_settlement_messages() -> None:
    market = Market({"a": "4"})
    node = market.nodes["a"]
    quote = node.quote("arith")
    assert quote.price == node.bid.price("arith") and quote.valid_until == 1_300
    assert valid_signature(ADDRESS["a"], quote.digest(market.domain), quote.signature)
    assert Quote.from_json(quote.to_json()) == quote
    assert node.quote("arith") is quote  # held until half its life is over
    # The same bytes under the settlement domain do not verify: the two domains differ.
    as_commit = market.domain.digest(commit_hash(quote.task_class, ADDRESS["a"], quote.price, quote.task_class))
    assert not valid_signature(ADDRESS["a"], as_commit, quote.signature)
    registration = node.registration("https://provider.example")
    assert valid_signature(ADDRESS["a"], registration.digest(market.domain), registration.signature)
    assert Registration.from_json(registration.to_json()) == registration
    moved = Registration(**{**registration.__dict__, "endpoint": "https://evil.example"})
    assert not valid_signature(ADDRESS["a"], moved.digest(market.domain), moved.signature)
    with pytest.raises(ProviderError):
        node.quote("unknown")


def test_commit_reveal_settles_and_teaches_the_bid() -> None:
    market = Market({"a": "4", "b": " 4\n", "trusted": "4"})
    auth, signature = market.authorization()
    a, b = market.nodes["a"], market.nodes["b"]
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    assert a.commit(auth, signature, PROMPT, "arith") == commit_a and market.access["a"].calls == 1
    reveal_a, reveal_b = a.reveal(auth.job_key(), commit_b), b.reveal(auth.job_key(), commit_a)
    assert reveal_a.answer_hash == reveal_b.answer_hash == answer_hash("4")
    settlement = Settlement(
        auth, price_a=reveal_a.price, answer_hash_a=reveal_a.answer_hash, salt_a=reveal_a.salt,
        price_b=reveal_b.price, answer_hash_b=reveal_b.answer_hash, salt_b=reveal_b.salt,
        caller_sig=signature, sig_a=reveal_a.signature, sig_b=reveal_b.signature,
    )  # fmt: skip
    (event,) = market.backend.submit([settlement]).settled
    assert event.outcome is Outcome.AGREED and event.paid_a == commit_a.price - commit_a.price * 200 // 20000
    before = a.bid.pass_rate("arith")
    a.refresh()
    assert a.bid.pass_rate("arith") > before and a.bid.snapshot("arith")["judged"] == 1
    a.refresh()
    assert a.bid.snapshot("arith")["judged"] == 1  # a call is judged once


def test_provider_refuses_jobs_it_should_not_work_on() -> None:
    market = Market({"a": "4", "b": "4", "trusted": "4"})
    node = market.nodes["a"]
    auth, signature = market.authorization()
    cases: list[tuple[str, tuple[Any, ...]]] = [
        ("bad_caller_signature", (auth, KEYS["x"].sign_digest(market.domain.digest(auth.job_key())), PROMPT, "arith")),
        ("wrong_prompt", (auth, signature, "another prompt", "arith")),
        ("unknown_task_class", (auth, signature, PROMPT, "trace")),
        ("not_named", market.authorization(provider_a=ADDRESS["x"]) + (PROMPT, "arith")),
        ("price_above_max", market.authorization(max_price_a=1) + (PROMPT, "arith")),
        ("too_late", market.authorization(reveal_deadline=1_002) + (PROMPT, "arith")),
        ("wrong_job", market.authorization(token=ADDRESS["x"]) + (PROMPT, "arith")),
    ]
    for code, arguments in cases:
        with pytest.raises(ProviderError) as refused:
            node.commit(*arguments)
        assert refused.value.code == code, code
    assert market.access["a"].calls == 0  # nothing was bought for a refused job
    with pytest.raises(ProviderError) as refused:
        market.nodes["trusted"].commit(*market.authorization(provider_a=ADDRESS["trusted"], trusted_provider=ADDRESS["a"]), PROMPT, "arith")
    assert refused.value.code == "role_not_offered"

    unfunded = ProviderNode(
        signer=KEYS["a"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="a",
        access=market.access["a"], bid=StandingBid(200, 100_000), clock=market.clock,
        funds_check=lambda auth, open_budget: "insufficient_credit",
    )  # fmt: skip
    with pytest.raises(ProviderError) as refused:
        unfunded.commit(auth, signature, PROMPT, "arith")
    assert refused.value.code == "job_not_backed" and market.access["a"].calls == 0


def test_provider_reveals_only_against_a_commitment_its_counterparty_signed() -> None:
    market = Market({"a": "4", "b": "4"})
    auth, signature = market.authorization()
    a, b = market.nodes["a"], market.nodes["b"]
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    forged = CommitReply(commit_b.job_key, commit_b.price, keccak256(b"made up"), commit_b.signature)
    with pytest.raises(ProviderError) as refused:
        a.reveal(auth.job_key(), forged)
    assert refused.value.code == "bad_counterparty_commit"
    with pytest.raises(ProviderError):
        a.reveal(auth.job_key(), commit_a)  # its own commitment is not its counterparty's
    reveal = a.reveal(auth.job_key(), commit_b)
    assert a.reveal(auth.job_key(), commit_b) == reveal
    market.clock.now = 1_300
    with pytest.raises(ProviderError) as refused:
        b.reveal(auth.job_key(), commit_a)
    assert refused.value.code == "too_late"
    with pytest.raises(ProviderError) as refused:
        a.reveal(keccak256(b"unknown job"), commit_b)
    assert refused.value.status == 404


def test_trusted_provider_needs_both_signed_commitments_and_signs_them() -> None:
    market = Market({"a": "4", "b": "5", "trusted": "4"})
    auth, signature = market.authorization()
    a, b, trusted = market.nodes["a"], market.nodes["b"], market.nodes["trusted"]
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    forged = CommitReply(commit_b.job_key, commit_b.price, keccak256(b"later"), commit_b.signature)
    with pytest.raises(ProviderError) as refused:
        trusted.trusted(auth, signature, PROMPT, "arith", commit_a, forged)
    assert refused.value.code == "bad_commit" and market.access["trusted"].calls == 0
    reply = trusted.trusted(auth, signature, PROMPT, "arith", commit_a, commit_b)
    reveal_a, reveal_b = a.reveal(auth.job_key(), commit_b), b.reveal(auth.job_key(), commit_a)
    settlement = Settlement(
        auth, price_a=reveal_a.price, answer_hash_a=reveal_a.answer_hash, salt_a=reveal_a.salt,
        price_b=reveal_b.price, answer_hash_b=reveal_b.answer_hash, salt_b=reveal_b.salt,
        price_trusted=reply.price, trusted_hash=reply.answer_hash,
        caller_sig=signature, sig_a=reveal_a.signature, sig_b=reveal_b.signature, trusted_sig=reply.signature,
    )  # fmt: skip
    (event,) = market.backend.submit([settlement]).settled
    assert event.outcome is Outcome.ESCALATED and event.paid_a > 0 and event.paid_b == 0 and event.paid_trusted > 0
    b.refresh()
    assert b.bid.pass_rate("arith") < Fraction(7, 10)  # B paid upstream and was not paid: its bid goes up
    assert b.bid.price("arith") > a.bid.price("arith")


def test_one_answer_is_bought_once_and_judged_once_across_a_superseded_job() -> None:
    """The three-rung mapping: a first job is dropped, a second runs on the same prompt."""
    market = Market({"a": "4", "b": "4"})
    a = market.nodes["a"]
    first, first_signature = market.authorization(nonce=1)
    second, second_signature = market.authorization(nonce=2)
    a.commit(first, first_signature, PROMPT, "arith")
    commit_a = a.commit(second, second_signature, PROMPT, "arith")
    commit_b = market.nodes["b"].commit(second, second_signature, PROMPT, "arith")
    assert market.access["a"].calls == 1 and a.spent_nano == 100_000
    reveal_a = a.reveal(second.job_key(), commit_b)
    reveal_b = market.nodes["b"].reveal(second.job_key(), commit_a)
    settlement = Settlement(
        second, price_a=reveal_a.price, answer_hash_a=reveal_a.answer_hash, salt_a=reveal_a.salt,
        price_b=reveal_b.price, answer_hash_b=reveal_b.answer_hash, salt_b=reveal_b.salt,
        caller_sig=second_signature, sig_a=reveal_a.signature, sig_b=reveal_b.signature,
    )  # fmt: skip
    market.backend.submit([settlement])
    a.refresh()
    assert a.bid.snapshot("arith") | {"judged": 1, "calls": 1} == a.bid.snapshot("arith")


def test_a_job_that_never_settles_counts_as_unpaid_once_it_expires() -> None:
    market = Market({"a": "4"})
    a = market.nodes["a"]
    a.commit(*market.authorization(), PROMPT, "arith")
    a.refresh()
    assert a.bid.snapshot("arith")["judged"] == 0
    market.clock.now = 2_000
    a.refresh()
    assert a.bid.snapshot("arith")["judged"] == 1 and a.bid.pass_rate("arith") < Fraction(7, 10)


def test_a_failed_model_call_is_no_answer_and_its_cost_still_counts() -> None:
    class Failing:
        def answer(self, prompt: str, task_class: str) -> ModelReply:
            raise ModelFailure("upstream down", cost_nano=250_000)

    market = Market({"a": "4"})
    node = ProviderNode(
        signer=KEYS["a"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="a",
        access=Failing(), bid=StandingBid(200, 100_000), clock=market.clock, allow_unfunded_jobs=True,
    )  # fmt: skip
    # It still commits (the contract cannot settle a job with one commitment) and then cannot reveal.
    auth, signature = market.authorization()
    commit = node.commit(auth, signature, PROMPT, "arith")
    other = ProviderNode(
        signer=KEYS["b"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="b",
        access=RecordedAccess({PROMPT: ("4", 1)}), bid=StandingBid(200, 100_000), clock=market.clock,
        allow_unfunded_jobs=True,
    )  # fmt: skip
    with pytest.raises(ProviderError) as refused:
        node.reveal(auth.job_key(), other.commit(auth, signature, PROMPT, "arith"))
    assert refused.value.code == "no_answer" and node.spent_nano == 250_000
    assert commit.commitment != bytes(32) and node.bid.mean_cost_nano("arith") == 250_000


def test_http_server_speaks_the_protocol() -> None:
    market = Market({"a": "4", "b": "4", "trusted": "4"})
    http = {name: TestClient(create_provider_app(node)) for name, node in market.nodes.items()}
    clients = {
        name: ProviderClient("http://provider", client, token=market.nodes[name].access_token)
        for name, client in http.items()
    }
    info = clients["a"].info()
    assert info.address == ADDRESS["a"] and info.roles == ("low_cost",) and info.chain_id == 31337
    quote = clients["a"].quote("arith")
    assert valid_signature(ADDRESS["a"], quote.digest(market.domain), quote.signature)
    auth, signature = market.authorization()
    commit_a = clients["a"].commit(auth, signature, PROMPT, "arith")
    commit_b = clients["b"].commit(auth, signature, PROMPT, "arith")
    reveal_a = clients["a"].reveal(auth.job_key(), commit_b)
    assert reveal_a.answer == "4" and reveal_a.answer_hash == answer_hash("4")
    trusted = clients["trusted"].trusted(auth, signature, PROMPT, "arith", commit_a, commit_b)
    assert trusted.answer_hash == answer_hash("4")
    clients["a"].settled(auth.job_key())

    with pytest.raises(ProtocolError) as refused:
        clients["a"].quote("nope")
    assert refused.value.code == "unknown_task_class" and refused.value.status == 400
    bearer = {"Authorization": f"Bearer {market.nodes['a'].access_token}"}
    assert http["a"].post("/v1/commit", content=b"not json", headers=bearer).status_code == 400
    assert http["a"].post("/v1/commit", json=[1], headers=bearer).json()["error"]["code"] == "bad_request"
    assert http["a"].post("/v1/commit", json={"authorization": {}}, headers=bearer).json()["error"]["code"] == "bad_request"
    assert http["a"].post("/v1/reveal", json={"job_key": "0x00"}, headers=bearer).status_code == 400
    assert http["a"].post("/v1/commit", content=b"x" * 300_000, headers=bearer).status_code == 413


def test_provider_client_turns_garbage_into_protocol_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/quote":
            return httpx.Response(200, json={"provider": "0x12"})
        if request.url.path == "/v1/provider":
            return httpx.Response(200, text="<html>")
        raise httpx.ConnectError("refused")

    client = ProviderClient("http://provider", httpx.Client(transport=httpx.MockTransport(handler)))
    for call in (lambda: client.quote("arith"), client.info, lambda: client.reveal(bytes(32), CommitReply(bytes(32), 1, bytes(32), b""))):
        with pytest.raises(ProtocolError):
            call()
    client.settled(bytes(32))  # best effort: never raises


def test_openai_compatible_access_prices_a_call_from_its_usage() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ANSWER: 4"}}], "usage": {"prompt_tokens": 100, "completion_tokens": 50}})

    access = OpenAICompatibleAccess(
        base_url="https://llm.example/v1", api_key="sk-test", model="m", in_nano_per_mtok=90_000_000,
        out_nano_per_mtok=360_000_000, http=httpx.Client(transport=httpx.MockTransport(handler)),
    )  # fmt: skip
    reply = access.answer("2+2", "arith")
    assert reply == ModelReply("4", 100 * 90 + 50 * 360)
    assert seen[0].headers["authorization"] == "Bearer sk-test" and json.loads(seen[0].content)["model"] == "m"
    failing = OpenAICompatibleAccess(
        base_url="https://llm.example/v1", api_key="sk-test", model="m", in_nano_per_mtok=1, out_nano_per_mtok=1,
        http=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(500, text="boom"))),
    )  # fmt: skip
    with pytest.raises(ModelFailure) as failure:
        failing.answer("2+2", "arith")
    assert "sk-test" not in str(failure.value)


# ---- buying answers over MPP, mocked --------------------------------------------------------

SERVICE_URL = "https://openrouter.mpp.example/v1/chat/completions"
RECIPIENT = "0xca4e835F803cB0b7C428222B3A3B98518d4779Fe"
SECRET = "test-server-secret"


class FakeService:
    """An MPP service: 402 with charge and session offers, verifies the credential's challenge id,
    answers with a receipt. Nothing is paid; the 'transaction hash' is made up."""

    def __init__(self, amount: int = 450, currency: str = OUSD, status: int = 200, chain_id: int = 4217) -> None:
        self.amount, self.currency, self.status, self.chain_id = amount, currency, status, chain_id
        self.paid: list[Credential] = []
        self.requests = 0
        self.reject_credentials = False

    def challenge(self, intent: str) -> Challenge:
        return Challenge.create(
            secret_key=SECRET, realm="openrouter.mpp.example", method="tempo", intent=intent,
            request={"amount": str(self.amount), "currency": self.currency, "recipient": RECIPIENT,
                     "methodDetails": {"chainId": self.chain_id, "feePayer": True}},
        )  # fmt: skip

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        authorization = request.headers.get("authorization", "")
        if not authorization.startswith("Payment "):
            headers = [("www-authenticate", self.challenge(intent).to_www_authenticate("openrouter.mpp.example")) for intent in ("charge", "session")]
            return httpx.Response(402, headers=headers, json={"type": "payment-required"})
        credential = Credential.from_authorization(authorization)
        if self.reject_credentials:
            return httpx.Response(402, headers=[("www-authenticate", self.challenge("charge").to_www_authenticate("openrouter.mpp.example"))])
        self.paid.append(credential)
        receipt = {"status": "success", "timestamp": "2026-12-15T12:00:00Z", "reference": "0x" + "ab" * 32, "method": "tempo"}
        header = base64.urlsafe_b64encode(json.dumps(receipt).encode()).rstrip(b"=").decode()
        body = {"choices": [{"message": {"content": "2 and 2.\nANSWER: 4"}}]} if self.status == 200 else {"error": "upstream"}
        return httpx.Response(self.status, headers={"payment-receipt": header}, json=body)


class _Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


def fake_method(intent: str = "charge") -> ClientMethod:
    """A payment method that signs nothing: its credential only echoes the challenge."""

    async def create_credential(params: Any) -> str:
        return Credential(challenge=params.challenge.to_echo(), payload={"type": "test", "signature": "0x00"}).to_authorization()

    method = Method(name="tempo", intent=intent, request_model=_Loose, payload_model=_Loose)
    return ClientMethod(method=method, create_credential=create_credential)


def upstream(**changes: Any) -> UpstreamService:
    return UpstreamService(**{"service": "openrouter", "url": SERVICE_URL, "model": "openai/gpt-oss-120b", **changes})


def access_for(service: FakeService, limits: SpendLimits, clock: Clock | None = None, **changes: Any) -> MppAccess:
    config = upstream(**changes)
    ledger = SpendLedger(limits, clock or Clock())
    return MppAccess(config, [fake_method(config.intent)], ledger, inner=httpx.MockTransport(service))


LIMITS = SpendLimits(daily_cap=1_000, per_call_max=500, session_deposit_cap=1_000)


def test_mpp_access_refuses_to_start_without_all_three_limits() -> None:
    for broken in ({"daily_cap": 0}, {"per_call_max": 0}, {"session_deposit_cap": 0}, {"per_call_max": 2_000}, {"daily_cap": True}):
        with pytest.raises(ValueError, match="refusing to start"):
            SpendLimits(**{"daily_cap": 1_000, "per_call_max": 500, "session_deposit_cap": 1_000, **broken})
    with pytest.raises(TypeError):
        SpendLimits(daily_cap=1_000, per_call_max=500)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="refusing to start"):
        MppAccess(upstream(), [fake_method()], None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="refusing to start"):
        MppAccess(upstream(), [], SpendLedger(LIMITS))
    with pytest.raises(ValueError):
        upstream(url="http://plain.example/v1")
    with pytest.raises(ValueError):
        upstream(intent="subscription")


def test_mpp_charge_pays_the_challenge_and_records_the_amount_and_receipt() -> None:
    service = FakeService(amount=450)
    access = access_for(service, LIMITS)
    try:
        reply = access.answer("2+2", "arith")
        assert reply.text == "4" and reply.cost_nano == 450_000
        details = dict(reply.upstream)
        assert details == {
            "service": "openrouter", "intent": "charge", "amount": "450", "currency": OUSD, "recipient": RECIPIENT,
            "reference": "0x" + "ab" * 32, "confirmed": "true",
        }  # fmt: skip
        assert service.requests == 2 and len(service.paid) == 1
        assert service.paid[0].challenge.intent == "charge"  # the session offer was not taken
        assert access.ledger.spent_today == 450 and len(access.payments) == 1
    finally:
        access.close()


def test_mpp_session_intent_is_chosen_per_service() -> None:
    service = FakeService(amount=450)
    access = access_for(service, LIMITS, intent="session")
    try:
        reply = access.answer("2+2", "arith")
        assert dict(reply.upstream)["intent"] == "session" and service.paid[0].challenge.intent == "session"
    finally:
        access.close()


def test_mpp_refuses_a_price_over_the_per_call_maximum_before_any_credential() -> None:
    service = FakeService(amount=501)
    access = access_for(service, LIMITS)
    try:
        with pytest.raises(ModelFailure, match="per-call maximum") as failure:
            access.answer("2+2", "arith")
        assert failure.value.cost_nano == 0 and not service.paid and access.ledger.spent_today == 0
    finally:
        access.close()


def test_mpp_daily_cap_stops_spending_and_resets_the_next_day() -> None:
    clock = Clock(86_400 * 10 + 5)
    service = FakeService(amount=450)
    access = access_for(service, LIMITS, clock)
    try:
        access.answer("1", "arith")
        access.answer("2", "arith")
        with pytest.raises(ModelFailure, match="daily cap"):
            access.answer("3", "arith")
        assert len(service.paid) == 2 and access.ledger.spent_today == 900
        clock.now += 86_400
        access.answer("4", "arith")
        assert len(service.paid) == 3 and access.ledger.spent_today == 450 and access.ledger.total == 1_350
    finally:
        access.close()


def test_mpp_pays_only_the_configured_currency_and_chain() -> None:
    for service in (FakeService(currency="0x" + "99" * 20), FakeService(chain_id=1)):
        access = access_for(service, LIMITS)
        try:
            with pytest.raises(ModelFailure, match="not paid"):
                access.answer("2+2", "arith")
            assert not service.paid and access.ledger.spent_today == 0
        finally:
            access.close()


def test_mpp_failure_after_payment_still_counts_the_payment() -> None:
    service = FakeService(amount=450, status=500)
    access = access_for(service, LIMITS)
    try:
        with pytest.raises(ModelFailure) as failure:
            access.answer("2+2", "arith")
        assert failure.value.cost_nano == 450_000 and access.ledger.spent_today == 450
        assert access.payments[0].confirmed and access.payments[0].amount == 450
    finally:
        access.close()


def test_mpp_a_402_after_a_credential_was_sent_stays_counted_as_spent() -> None:
    """The upstream's word that it was not paid is not proof: it holds the signed payment."""
    service = FakeService(amount=450)
    service.reject_credentials = True
    access = access_for(service, LIMITS)
    try:
        with pytest.raises(ModelFailure, match="refused") as failure:
            access.answer("2+2", "arith")
        assert failure.value.cost_nano == 450_000 and dict(failure.value.upstream)["confirmed"] == "false"
        assert access.ledger.spent_today == 450 and access.ledger.total == 450
        assert len(access.payments) == 1 and not access.payments[0].confirmed
        assert not hasattr(access.ledger, "release")  # nothing gives a reservation back
        # Retrying cannot pass the daily cap: the second refusal fills it and the third is never paid.
        with pytest.raises(ModelFailure, match="refused"):
            access.answer("2+2", "arith")
        requests = service.requests
        with pytest.raises(ModelFailure, match="daily cap") as capped:
            access.answer("2+2", "arith")
        assert capped.value.cost_nano == 0 and access.ledger.spent_today == 900
        assert service.requests == requests + 1  # the unpaid request only: no credential went out
    finally:
        access.close()


def test_mpp_breaker_stops_paying_a_service_that_keeps_refusing() -> None:
    clock = Clock(86_400 * 10)
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    service = FakeService(amount=10)
    service.reject_credentials = True
    config = upstream()
    ledger = SpendLedger(limits, clock, max_consecutive_refusals=3, refusal_cooldown=600)
    access = MppAccess(config, [fake_method()], ledger, inner=httpx.MockTransport(service))
    twin = MppAccess(config, [fake_method()], ledger, inner=httpx.MockTransport(service))  # same service, same payer
    other_service = FakeService(amount=10)
    other = MppAccess(upstream(service="anthropic"), [fake_method()], ledger, inner=httpx.MockTransport(other_service))
    try:
        for attempt in (access, twin, access):
            with pytest.raises(ModelFailure, match="refused"):
                attempt.answer("2+2", "arith")
        assert ledger.spent_today == 30 and ledger.consecutive_refusals("openrouter") == 3
        requests = service.requests
        for attempt in (access, twin):
            with pytest.raises(ModelFailure, match="in a row without delivering") as open_breaker:
                attempt.answer("2+2", "arith")
            assert open_breaker.value.cost_nano == 0
        assert service.requests == requests and ledger.spent_today == 30  # nothing was sent at all
        assert other.answer("2+2", "arith").text == "4"  # the breaker is per service
        # After the cooldown one payment is tried; refused again, the breaker is open again at once.
        clock.now += 601
        with pytest.raises(ModelFailure, match="refused"):
            access.answer("2+2", "arith")
        with pytest.raises(ModelFailure, match="in a row without delivering"):
            twin.answer("2+2", "arith")
        assert ledger.spent_today == 50
        # A delivered answer closes it.
        clock.now += 601
        service.reject_credentials = False
        assert access.answer("2+2", "arith").text == "4" and ledger.consecutive_refusals("openrouter") == 0
        assert twin.answer("2+2", "arith").text == "4"
    finally:
        access.close()
        twin.close()
        other.close()


def test_mpp_breaker_counts_error_answers_after_payment_and_only_consecutive_ones() -> None:
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    service = FakeService(amount=10, status=500)
    access = access_for(service, limits)
    try:
        for _ in range(2):
            with pytest.raises(ModelFailure, match="500 after payment"):
                access.answer("2+2", "arith")
        service.status = 200
        access.answer("2+2", "arith")  # delivered: the count starts again
        service.status = 500
        for _ in range(3):
            with pytest.raises(ModelFailure, match="500 after payment"):
                access.answer("2+2", "arith")
        with pytest.raises(ModelFailure, match="in a row without delivering"):
            access.answer("2+2", "arith")
        assert access.ledger.spent_today == 60
    finally:
        access.close()
    for bad in ({"max_consecutive_refusals": 0}, {"refusal_cooldown": 0}):
        with pytest.raises(ValueError, match="refusing to start"):
            SpendLedger(limits, **bad)


def test_spend_ledger_is_exact() -> None:
    ledger = SpendLedger(SpendLimits(daily_cap=100, per_call_max=60, session_deposit_cap=100), Clock())
    ledger.reserve(60)
    with pytest.raises(SpendRefused):
        ledger.reserve(41)
    ledger.reserve(40)
    with pytest.raises(SpendRefused):
        ledger.reserve(1)
    with pytest.raises(SpendRefused):
        ledger.reserve(0)
    assert ledger.spent_today == 100 and ledger.total == 100


# ---- a provider only works for jobs somebody will pay for ------------------------------------------


def test_a_provider_refuses_to_start_without_a_funds_check() -> None:
    market = Market({"a": "4"})
    common: dict[str, Any] = {
        "signer": KEYS["a"], "domain": market.domain, "token": TOKEN, "task_classes": ("arith",),
        "roles": ("low_cost",), "family": "a", "access": market.access["a"], "bid": StandingBid(200, 100_000),
    }  # fmt: skip
    with pytest.raises(ValueError, match="refusing to start"):
        ProviderNode(**common)
    with pytest.raises(ValueError, match="at least 32"):
        ProviderNode(**common, allow_unfunded_jobs=True, access_token="short")
    assert ProviderNode(**common, allow_unfunded_jobs=True).access_token  # the explicit testing flag
    with pytest.raises(ValueError):
        Limits(new_jobs_per_minute=0)


@pytest.mark.parametrize(
    ("reason", "spoil"),
    [
        ("insufficient_credit", lambda m, auth: m.set_credit(0)),
        ("credit_not_locked", lambda m, auth: m.unlock(auth.caller)),
        ("trusted_provider_not_allowlisted", lambda m, auth: m.backend.set_trusted_provider(ADDRESS["trusted"], False)),
        ("fee_above_max", lambda m, auth: m.backend.set_fee_bps(300)),
        ("nonce_used", lambda m, auth: m.use_nonce(auth)),
        ("contract_unreadable", lambda m, auth: m.break_reader()),
    ],
)
def test_no_model_call_is_bought_for_a_job_the_contract_does_not_back(reason: str, spoil: Any) -> None:
    market = BackedMarket({"a": "4", "b": "4", "trusted": "4"})
    auth, signature = market.authorization()
    spoil(market, auth)
    for name, call in (
        ("a", lambda: market.nodes["a"].commit(auth, signature, PROMPT, "arith")),
        ("trusted", lambda: market.nodes["trusted"].trusted(auth, signature, PROMPT, "arith", market.fake_commit("a", auth), market.fake_commit("b", auth))),
    ):  # fmt: skip
        with pytest.raises(ProviderError) as refused:
            call()
        assert (refused.value.code, refused.value.status) == ("job_not_backed", 409), name
        assert reason in refused.value.message
        assert market.access[name].calls == 0 and market.nodes[name].spent_nano == 0


def test_a_forged_authorization_is_refused_before_the_contract_is_even_read() -> None:
    market = BackedMarket({"a": "4"})
    auth, signature = market.authorization()
    raised = dataclasses.replace(auth, budget=auth.budget * 10)
    reads = []
    market.nodes["a"]._funds_check = lambda a, b: reads.append(a) or None  # type: ignore[func-returns-value]
    for bad_auth, bad_signature in ((raised, signature), (auth, KEYS["b"].sign_digest(market.domain.digest(auth.job_key())))):
        with pytest.raises(ProviderError) as refused:
            market.nodes["a"].commit(bad_auth, bad_signature, PROMPT, "arith")
        assert refused.value.code == "bad_caller_signature"
    assert reads == [] and market.access["a"].calls == 0


def test_open_jobs_count_against_the_callers_credit() -> None:
    market = BackedMarket({"a": "4"}, credit=5_000)
    first, first_signature = market.authorization(nonce=1, budget=3_000)
    second, second_signature = market.authorization(nonce=2, budget=3_000, spec_hash=keccak256(b"another prompt"))
    market.nodes["a"].commit(first, first_signature, PROMPT, "arith")
    with pytest.raises(ProviderError) as refused:
        market.nodes["a"].commit(second, second_signature, "another prompt", "arith")
    assert refused.value.code == "job_not_backed" and "insufficient_credit" in refused.value.message
    assert market.access["a"].calls == 1
    market.clock.now += 1_500  # past the first job's expiry: it no longer counts as open
    assert market.nodes["a"]._open_jobs(first.caller, int(market.clock())) == {}


def test_callers_are_rate_limited_and_their_unsettled_exposure_is_capped() -> None:
    market = BackedMarket({"a": "4"}, limits=Limits(new_jobs_per_minute=3, max_open_exposure=10**9, max_open_jobs=10**6))
    node = market.nodes["a"]

    def job(nonce: int) -> tuple[JobAuthorization, bytes, str]:
        prompt = f"prompt {nonce}"
        market.access["a"]._answers[prompt] = ("4", 100_000)
        auth, signature = market.authorization(nonce=nonce, spec_hash=keccak256(prompt.encode()))
        return auth, signature, prompt

    for nonce in (1, 2, 3):
        auth, signature, prompt = job(nonce)
        node.commit(auth, signature, prompt, "arith")
    auth, signature, prompt = job(4)
    with pytest.raises(ProviderError) as refused:
        node.commit(auth, signature, prompt, "arith")
    assert (refused.value.code, refused.value.status) == ("caller_rate_limited", 429) and market.access["a"].calls == 3
    market.clock.now += 61
    node.commit(auth, signature, prompt, "arith")  # a minute later it is accepted
    assert market.access["a"].calls == 4

    # Exposure: what this provider could be owed by one caller's unsettled jobs.
    capped = BackedMarket({"a": "4"}, limits=Limits(max_open_exposure=2_500))
    node = capped.nodes["a"]
    for nonce in (1, 2):
        prompt = f"prompt {nonce}"
        capped.access["a"]._answers[prompt] = ("4", 100_000)
        auth, signature = capped.authorization(nonce=nonce, spec_hash=keccak256(prompt.encode()))  # max_price_a 1_000
        node.commit(auth, signature, prompt, "arith")
    capped.access["a"]._answers["prompt 3"] = ("4", 100_000)
    auth, signature = capped.authorization(nonce=3, spec_hash=keccak256(b"prompt 3"))
    with pytest.raises(ProviderError) as refused:
        node.commit(auth, signature, "prompt 3", "arith")
    assert (refused.value.code, refused.value.status) == ("caller_exposure_cap", 429) and capped.access["a"].calls == 2
    jobs = BackedMarket({"a": "4"}, limits=Limits(max_open_jobs=1))
    first, first_signature = jobs.authorization(nonce=1)
    jobs.nodes["a"].commit(first, first_signature, PROMPT, "arith")
    jobs.access["a"]._answers["prompt 2"] = ("4", 1)
    second, second_signature = jobs.authorization(nonce=2, spec_hash=keccak256(b"prompt 2"))
    with pytest.raises(ProviderError) as refused:
        jobs.nodes["a"].commit(second, second_signature, "prompt 2", "arith")
    assert refused.value.code == "caller_exposure_cap"


def test_only_a_relayer_holding_the_registered_token_can_give_a_provider_work() -> None:
    market = BackedMarket({"a": "4"})
    node = market.nodes["a"]
    http = TestClient(create_provider_app(node))
    auth, signature = market.authorization()
    body = {"authorization": auth.to_json(), "caller_signature": to_hex(signature), "prompt": PROMPT, "task_class": "arith"}
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": node.access_token}, {"Authorization": "Bearer "}):
        for path, payload in (("/v1/commit", body), ("/v1/trusted", body), ("/v1/quote", {"task_class": "arith"}),
                              ("/v1/reveal", {}), ("/v1/settled", {})):  # fmt: skip
            refused = http.post(path, json=payload, headers=headers)
            assert refused.status_code == 401 and refused.json()["error"]["code"] == "unauthorized", (path, headers)
    assert market.access["a"].calls == 0
    assert http.get("/v1/provider").status_code == 200  # identity is public; it costs nothing
    # The token is in the signed registration, bound by its hash, and nowhere in a repr.
    registration = node.registration("https://provider.example")
    assert registration.access_token == node.access_token and node.access_token not in repr(registration)
    assert valid_signature(node.address, registration.digest(market.domain), registration.signature)
    swapped = Registration.from_json(registration.to_json() | {"access_token": "x" * 40})
    assert not valid_signature(node.address, swapped.digest(market.domain), swapped.signature)
    assert Registration.from_json(registration.to_json()) == registration
    ok = http.post("/v1/commit", json=body, headers={"Authorization": f"Bearer {node.access_token}"})
    assert ok.status_code == 200 and market.access["a"].calls == 1


class BackedMarket(Market):
    """`Market` with the contract mirror as the funds check and helpers to spoil each condition."""

    def __init__(self, answers: dict[str, str | None], credit: int | None = None, limits: Limits | None = None) -> None:
        super().__init__(answers)
        if credit is not None:
            self.set_credit(credit)
        if limits is not None:
            for node in self.nodes.values():
                node.limits = limits

    def set_credit(self, amount: int) -> None:
        self.backend._account(TOKEN, ADDRESS["caller"]).balance = amount

    def unlock(self, caller: bytes) -> None:
        self.backend._account(TOKEN, caller).locked_until = 0

    def use_nonce(self, auth: JobAuthorization) -> None:
        self.backend._nonces.add((auth.caller, auth.nonce))

    def break_reader(self) -> None:
        def broken(*_: Any) -> int:
            raise OSError("rpc down")

        self.backend.credit_of = broken  # type: ignore[method-assign]

    def fake_commit(self, name: str, auth: JobAuthorization) -> CommitReply:
        commitment = keccak256(name.encode())
        digest = self.domain.digest(commit_hash(auth.job_key(), ADDRESS[name], 1_000, commitment))
        return CommitReply(auth.job_key(), 1_000, commitment, KEYS[name].sign_digest(digest))


# ---- watcher duty: evidence on record before the deadline ------------------------------------


def run_disputed_job(market: Market) -> tuple[JobAuthorization, bytes, Any, Any, Any, Any, Any]:
    auth, signature = market.authorization()
    a, b, trusted = market.nodes["a"], market.nodes["b"], market.nodes["trusted"]
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    reveal_a, reveal_b = a.reveal(auth.job_key(), commit_b), b.reveal(auth.job_key(), commit_a)
    reply = trusted.trusted(auth, signature, PROMPT, "arith", commit_a, commit_b)
    return auth, signature, commit_a, commit_b, reveal_a, reveal_b, reply


def test_watcher_builds_post_reveal_five_minutes_before_the_reveal_deadline() -> None:
    market = Market({"a": "4", "b": "5", "trusted": "5"})
    market.clock.now = 100.0
    heard: list[WatchAlert] = []
    market.nodes["a"]._on_alert = heard.append
    auth, signature, commit_a, _, _, reveal_b, reply = run_disputed_job(market)
    a = market.nodes["a"]
    market.clock.now = 999.0
    assert a.watch() == []  # the reveal deadline is 1300: nothing until five minutes before it
    market.clock.now = 1_000.0
    (alert,) = a.watch()
    assert heard == [alert] and a.alerts == [alert] and a.watch() == []  # raised once
    assert alert.function == "postReveal" and alert.deadline == 1_300 and alert.sender == ADDRESS["a"]
    assert alert.to == market.backend.address and alert.chain_id == market.backend.chain_id
    assert "UNSETTLED JOB" in alert.text() and to_hex(alert.data) in alert.text()
    # The transaction is the contract's postReveal with this provider's own signed commit: decode and apply it.
    assert alert.data[:4] == POST_REVEAL
    fields = decode(POST_REVEAL_TYPES, alert.data[4:])
    assert fields[0] == tuple(to_hex(v) if isinstance(v, bytes) and len(v) == 20 else v for v in auth.values())
    market.backend.post_reveal(ADDRESS["a"], auth, *fields[1:])
    assert market.backend.posted_evidence(auth.job_key())[0] == commit_a.commitment
    # With it on record, a settler that leaves A's reveal out is refused.
    market.clock.now = 1_300.0
    hiding = Settlement(
        auth, price_a=commit_a.price, commitment_a=commit_a.commitment,
        price_b=reveal_b.price, answer_hash_b=reveal_b.answer_hash, salt_b=reveal_b.salt,
        price_trusted=reply.price, trusted_hash=reply.answer_hash,
        caller_sig=signature, sig_a=commit_a.signature, sig_b=reveal_b.signature, trusted_sig=reply.signature,
    )  # fmt: skip
    assert market.backend.submit([hiding]).rejected[0].reason is Reason.EVIDENCE_CONTRADICTS


def test_watcher_builds_post_trusted_answer_before_the_trusted_window_ends() -> None:
    market = Market({"a": "4", "b": "5", "trusted": "5"})
    market.clock.now = 100.0
    _, _, commit_a, commit_b, _, _, reply = run_disputed_job(market)
    trusted = market.nodes["trusted"]
    trusted._trusted_window = lambda: 3_600  # T would be 4900, so the expiry (2000) is the deadline
    trusted._simulate = lambda sender, data: "passes now" if sender is None else "wrong sender"
    market.clock.now = 1_699.0
    assert trusted.watch() == []
    market.clock.now = 1_700.0
    (alert,) = trusted.watch()
    assert alert.function == "postTrustedAnswer" and alert.deadline == 2_000 and alert.sender is None
    assert alert.simulation == "passes now" and alert.to_json()["transaction"]["from"] is None
    assert alert.data[:4] == POST_TRUSTED_ANSWER
    fields = decode(POST_TRUSTED_TYPES, alert.data[4:])
    assert fields[1:] == (reply.price, commit_a.commitment, commit_b.commitment, reply.answer_hash, reply.signature)

    # Without a known window the shortest the contract allows is assumed: the alert is early, not late.
    other = Market({"a": "4", "b": "5", "trusted": "5"})
    other.clock.now = 100.0
    run_disputed_job(other)
    other.clock.now = 1_300.0
    (early,) = other.nodes["trusted"].watch()
    assert early.deadline == 1_600


def test_watcher_is_silent_for_settled_jobs_and_adapts_to_short_deadlines() -> None:
    market = Market({"a": "4", "b": "4", "trusted": "4"})
    auth, signature = market.authorization()  # made at 1000 with the reveal deadline at 1300
    a, b = market.nodes["a"], market.nodes["b"]
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    reveal_a, reveal_b = a.reveal(auth.job_key(), commit_b), b.reveal(auth.job_key(), commit_a)
    # Revealed at 1000 with 300 s left: five minutes before is now, so the alert waits for the halfway point.
    assert a.watch() == []
    market.clock.now = 1_149.0
    assert a.watch() == []
    market.clock.now = 1_150.0
    assert len(a.watch()) == 1
    settlement = Settlement(
        auth, price_a=reveal_a.price, answer_hash_a=reveal_a.answer_hash, salt_a=reveal_a.salt,
        price_b=reveal_b.price, answer_hash_b=reveal_b.answer_hash, salt_b=reveal_b.salt,
        caller_sig=signature, sig_a=reveal_a.signature, sig_b=reveal_b.signature,
    )  # fmt: skip
    assert len(market.backend.submit([settlement]).settled) == 1
    assert b.watch() == [] and b.alerts == []  # settled: nothing to post
    market.clock.now = 1_400.0
    assert b.watch() == []


def test_alerts_are_served_to_the_token_holder_only() -> None:
    market = Market({"a": "4", "b": "5", "trusted": "5"})
    market.clock.now = 100.0
    auth, *_ = run_disputed_job(market)
    market.clock.now = 1_100.0
    http = TestClient(create_provider_app(market.nodes["a"]))
    assert http.get("/v1/alerts").status_code == 401
    body = http.get("/v1/alerts", headers={"Authorization": f"Bearer {market.nodes['a'].access_token}"}).json()
    (alert,) = body["alerts"]
    assert alert["function"] == "postReveal" and alert["job_key"] == to_hex(auth.job_key())
    assert alert["transaction"]["to"] == to_hex(market.backend.address) and alert["seconds_left"] == 200
