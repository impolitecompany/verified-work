"""Standing bids, the reference provider, and buying answers over MPP with every payment mocked.

No test here touches the network: provider servers are called through Starlette's test client and
MPP services are an `httpx.MockTransport` that issues a 402 challenge, checks the credential and
returns a receipt, as a real service does.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import threading
import time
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
    LocalSigner,
    Outcome,
    Reason,
    Settlement,
    commit_hash,
    mid_hash,
    to_hex,
    trusted_hash,
    valid_signature,
)
from vw_client.settlement_backend import (
    POST_MID_ANSWER,
    POST_REVEAL,
    POST_REVEAL_TYPES,
    POST_TRUSTED_ANSWER,
    POST_TRUSTED_TYPES,
    MemorySettlement,
)

TOKEN = bytes.fromhex(OUSD[2:])
KEYS = {name: LocalSigner(keccak256(f"provider-test-{name}".encode())) for name in ("caller", "a", "b", "mid", "trusted", "treasury", "x")}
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


def test_a_class_with_no_call_yet_bids_from_the_calls_seen_in_other_classes() -> None:
    """The live trusted provider's first job bid 34286 from a per_call_max of 20000 while its upstream call cost
    12054. One call in any class is evidence of what a call costs in every class: the same request is bought."""
    policy = BidPolicy(margin_bps=2000, prior_jobs=10, prior_pass_bps=7000)
    bid = StandingBid(0, initial_cost_nano=20_000 * 1_000, policy=policy)  # 34286 is ungrossed: no fee
    assert bid.price("arith") == bid.price("trace") == 34_286  # the live first bid, from the per-call limit
    bid.observe_cost("arith", 12_054 * 1_000)
    assert bid.mean_cost_nano("trace") == bid.mean_cost_nano("arith") == 12_054 * 1_000
    assert bid.price("trace") == bid.price("arith") < 20_700  # down at once, in every class
    bid.observe_cost("trace", 10_000 * 1_000)
    assert bid.mean_cost_nano("trace") == 10_000 * 1_000  # a class's own calls win once it has some
    assert bid.mean_cost_nano("string") == 11_027 * 1_000  # a class with none takes the pooled mean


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
        self.backend.set_mid_provider(ADDRESS["mid"])
        self.backend.deposit(ADDRESS["caller"], TOKEN, 10_000_000)
        self.backend.lock(ADDRESS["caller"], TOKEN, int(self.clock()) + 20 * 86_400)
        self.domain = self.backend.domain
        self.access: dict[str, RecordedAccess] = {}
        self.nodes: dict[str, ProviderNode] = {}
        for name, text in answers.items():
            self.access[name] = RecordedAccess({} if text is None else {PROMPT: (text, 100_000)})
            self.nodes[name] = ProviderNode(
                signer=KEYS[name], domain=self.domain, token=TOKEN, task_classes=("arith",),
                roles=(name,) if name in ("mid", "trusted") else ("low_cost",), family=name, access=self.access[name],
                bid=StandingBid(200, 100_000), clock=self.clock, outcome_source=self.backend.settled_event,
                funds_check=JobCheck(self.backend),
            )  # fmt: skip

    def authorization(self, nonce: int = 1, **changes: Any) -> tuple[JobAuthorization, bytes]:
        values: dict[str, Any] = {
            "caller": ADDRESS["caller"], "nonce": nonce, "token": TOKEN, "provider_a": ADDRESS["a"],
            "provider_b": ADDRESS["b"], "mid_provider": bytes(20), "trusted_provider": ADDRESS["trusted"],
            "task_class": task_class_id("arith"), "spec_hash": keccak256(PROMPT.encode()), "max_price_a": 1_000,
            "max_price_b": 1_000, "max_price_mid": 0,
            "max_price_trusted": 1_000, "max_fee_bps": 200, "max_flat_fee": 0, "budget": 5_000, "reveal_deadline": 1_300,
            "expiry": 2_000,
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


def test_a_job_whose_settlement_cannot_be_read_is_never_judged_unpaid() -> None:
    """Public nodes refuse some log queries. Taking that for "not paid" would raise the bid job after job."""
    market = Market({"a": "4", "b": "4"})
    auth, signature = market.authorization()
    a, b = market.nodes["a"], market.nodes["b"]
    commit_b = b.commit(auth, signature, PROMPT, "arith")
    a.commit(auth, signature, PROMPT, "arith")
    a.reveal(auth.job_key(), commit_b)

    def unreadable(job_key: bytes) -> None:
        raise OSError("query exceeds max block range 100000")

    a._outcome_source = unreadable
    before = a.bid.price("arith")
    market.clock.now = auth.expiry + 1
    a.refresh()
    assert a.bid.snapshot("arith")["judged"] == 0 and a.bid.price("arith") == before
    a._outcome_source = lambda job_key: None  # readable, and expired without a settlement: now it is unpaid
    a.refresh()
    assert a.bid.snapshot("arith")["judged"] == 1 and a.bid.price("arith") > before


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
        funds_check=lambda auth, open_budget, role: "insufficient_credit",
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


def test_one_answer_is_bought_once_and_judged_once_across_two_jobs_on_one_prompt() -> None:
    """A first job is abandoned (its other provider never committed), a second runs on the same prompt."""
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


def test_a_provider_without_an_answer_declines_to_commit_and_its_cost_still_counts() -> None:
    class Failing:
        calls = 0

        def answer(self, prompt: str, task_class: str) -> ModelReply:
            Failing.calls += 1
            raise ModelFailure("upstream down", cost_nano=250_000)

    market = Market({"a": "4"})
    node = ProviderNode(
        signer=KEYS["a"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="a",
        access=Failing(), bid=StandingBid(200, 100_000), clock=market.clock, allow_unfunded_jobs=True,
    )  # fmt: skip
    # It declines, so that the relayer can ask another provider; the job no longer counts against the caller.
    auth, signature = market.authorization()
    with pytest.raises(ProviderError) as declined:
        node.commit(auth, signature, PROMPT, "arith")
    assert declined.value.code == "no_answer" and node.spent_nano == 250_000
    assert node.bid.mean_cost_nano("arith") == 250_000 and node._open.get(auth.caller, {}) == {}
    assert node.watch() == []  # nothing committed: no watcher duty
    # Asked to commit all the same (the job has no other pair), it commits to a value it will never open.
    commit = node.commit(auth, signature, PROMPT, "arith", blank_ok=True)
    other = ProviderNode(
        signer=KEYS["b"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="b",
        access=RecordedAccess({PROMPT: ("4", 1)}), bid=StandingBid(200, 100_000), clock=market.clock,
        allow_unfunded_jobs=True,
    )  # fmt: skip
    with pytest.raises(ProviderError) as refused:
        node.reveal(auth.job_key(), other.commit(auth, signature, PROMPT, "arith"))
    assert refused.value.code == "no_answer" and commit.commitment != bytes(32)
    assert Failing.calls == 1 and node.spent_nano == 250_000  # the model was called once for all of it


def test_prepare_says_only_whether_there_is_an_answer_and_is_limited() -> None:
    calls: list[str] = []

    class Counting:
        def answer(self, prompt: str, task_class: str) -> ModelReply:
            calls.append(prompt)
            return ModelReply("4" if prompt == PROMPT else "", 1_000)

    market = Market({"a": "4"})

    def node(limits: Limits) -> ProviderNode:
        return ProviderNode(
            signer=KEYS["a"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="a",
            access=Counting(), bid=StandingBid(200, 100_000), clock=market.clock, allow_unfunded_jobs=True, limits=limits,
        )  # fmt: skip

    caller = KEYS["caller"].address
    one = node(Limits(prepares_per_caller_per_hour=2, prepares_per_hour=3))
    assert one.prepare(caller, PROMPT, "arith") is True and one.prepare(caller, "no answer to this", "arith") is False
    assert one.prepare(caller, PROMPT, "arith") is True and len(calls) == 2  # answered before: free, not counted
    # The commit that follows uses the answer already made.
    auth, signature = market.authorization()
    assert one.commit(auth, signature, PROMPT, "arith").commitment != bytes(32) and len(calls) == 2
    # Unbacked work is limited per caller and in total, and the limit forgets after an hour.
    with pytest.raises(ProviderError) as limited:
        one.prepare(caller, "a third prompt", "arith")
    assert limited.value.code == "prepare_limit" and len(calls) == 2
    assert one.prepare(KEYS["b"].address, "a third prompt", "arith") is False
    with pytest.raises(ProviderError) as total:
        one.prepare(KEYS["trusted"].address, "a fourth prompt", "arith")
    assert total.value.code == "prepare_limit" and len(calls) == 3
    market.clock.now += 3601
    assert one.prepare(caller, "a third prompt", "arith") is False and len(calls) == 4
    # A provider may not offer it at all, and an unknown task class is refused before any model call.
    with pytest.raises(ProviderError) as closed:
        node(Limits(prepares_per_caller_per_hour=0)).prepare(caller, PROMPT, "arith")
    assert closed.value.code == "prepare_not_offered"
    with pytest.raises(ProviderError):
        one.prepare(caller, PROMPT, "poetry")
    assert len(calls) == 4
    # Over HTTP: whether there is an answer and what the call cost, never the answer, and only for the
    # holder of the access token.
    http = TestClient(create_provider_app(one))
    client = ProviderClient("http://provider", http, token=one.access_token)
    assert client.prepare(caller, PROMPT, "arith") is True
    assert http.post("/v1/prepare", json={"caller": "0x" + caller.hex(), "prompt": PROMPT, "task_class": "arith"}).status_code == 401
    reply = http.post(
        "/v1/prepare", json={"caller": "0x" + caller.hex(), "prompt": PROMPT, "task_class": "arith"},
        headers={"Authorization": f"Bearer {one.access_token}"},
    )  # fmt: skip
    assert reply.json() == {"ready": True, "paid_now": False, "cost_nano": 1_000, "upstream": {}}  # bought earlier
    assert "4" not in json.dumps({k: v for k, v in reply.json().items() if k != "cost_nano"})
    report = client.prepare_report(caller, "a fifth prompt", "arith")
    assert (report.ready, report.paid_now, report.cost_nano) == (False, True, 1_000)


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
        self.content: str | None = "2 and 2.\nANSWER: 4"
        self.finish: str | None = None
        self.hold: threading.Event | None = None  # set: a request carrying a credential waits here
        self.credentials = 0
        self._count = threading.Lock()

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
        with self._count:
            self.credentials += 1
        if self.hold is not None:
            self.hold.wait(20)
        if self.reject_credentials:
            return httpx.Response(402, headers=[("www-authenticate", self.challenge("charge").to_www_authenticate("openrouter.mpp.example"))])
        self.paid.append(credential)
        receipt = {"status": "success", "timestamp": "2026-12-15T12:00:00Z", "reference": "0x" + "ab" * 32, "method": "tempo"}
        header = base64.urlsafe_b64encode(json.dumps(receipt).encode()).rstrip(b"=").decode()
        body = {"choices": [{"message": {"content": self.content}, "finish_reason": self.finish}]} if self.status == 200 else {"error": "upstream"}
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


def test_a_nonce_header_is_new_for_each_call_and_the_same_on_its_paid_retry() -> None:
    service, seen = FakeService(amount=100), []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-client-nonce"])
        return service(request)

    access = MppAccess(
        upstream(nonce_header="X-Client-Nonce"), [fake_method()], SpendLedger(LIMITS, Clock()), inner=httpx.MockTransport(record)
    )
    try:
        access.answer("2+2", "arith")
        access.answer("2+2", "arith")
        assert len(seen) == 4 and seen[0] == seen[1] != seen[2] == seen[3]
    finally:
        access.close()
    with pytest.raises(ValueError, match="nonce_header"):
        upstream(nonce_header="Authorization")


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


def test_mpp_breaker_counts_a_paid_answer_without_text_as_a_refusal() -> None:
    """A service that takes payment and returns nothing usable must not reset the breaker."""
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    service = FakeService(amount=10)
    access = access_for(service, limits)
    try:
        for empty in (None, "", "   ", None):
            if access.ledger.consecutive_refusals("openrouter") == 3:
                break
            service.content = empty
            with pytest.raises(ModelFailure, match="no answer: finish_reason=") as failure:
                access.answer("2+2", "arith")
            assert failure.value.cost_nano == 10_000
        assert access.ledger.consecutive_refusals("openrouter") == 3 and access.ledger.spent_today == 30
        paid = service.credentials
        with pytest.raises(ModelFailure, match="in a row without delivering"):
            access.answer("2+2", "arith")
        assert service.credentials == paid
    finally:
        access.close()


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("work\nANSWER: 95095", "95095"),
        ("**ANSWER:** 95095", "95095"),
        ("ANSWER:\n95095", "95095"),
        ("ANSWER:\n\n**95095**", "95095"),
        ("Final Answer: 95095", "95095"),
        ("answer: 3 is wrong\nso\nANSWER: 7", "7"),
        ("no marker 42", ""),
        ("ANSWER:   ", ""),
        ("The answer is 5", ""),
    ],
)
def test_read_answer_accepts_the_ways_models_write_the_marker(output: str, expected: str) -> None:
    """Gemma and Qwen bold the marker or put the answer on the next line; a cut-off chain of thought
    with no marker is still no answer."""
    from vw_client.canonical import canonical
    from vw_client.provider_server import read_answer

    assert canonical(read_answer(output, True)).decode() == expected
    assert read_answer(output, False) == output


@pytest.mark.parametrize(
    ("output", "finish", "expected"),
    [
        ("41010 2", "stop", "41010 2"),  # what gpt-oss sends when it leaves the marker out
        (" REVIEW\n", "end_turn", "REVIEW"),
        ("New York", "stop", "New York"),
        ("-1,234.50", "stop", "-1,234.50"),
        ("41010 2", "length", ""),  # cut off
        ("41010 2", None, ""),
        ("First I look at the list.\n41010 2", "stop", ""),  # more than the answer
        ("I'm sorry, but I can't help with that.", "stop", ""),  # refusals and notices are not values
        ("I can't help", "stop", ""),
        ("Unable to comply.", "stop", ""),
        ("The request could not be completed", "stop", ""),
        ("x" * 49, "stop", ""),
        ("ANSWER:", "stop", ""),  # a marker with nothing after it is not an answer
    ],
)
def test_a_bare_answer_is_a_finished_short_value(output: str, finish: str | None, expected: str) -> None:
    from vw_client.provider_server import bare_answer

    assert bare_answer(output, finish) == expected


def test_bare_answers_count_only_for_a_model_that_opted_in() -> None:
    """Three right answers in a row without the marker once cut gpt-oss off for an hour. Any other model still
    needs the marker, and still trips the breaker without it."""
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    service = FakeService(amount=10)
    service.content, service.finish = "41010 2", "stop"
    access = access_for(service, limits, bare_answer=True)
    strict = access_for(service, limits)
    try:
        assert [access.answer("line", "default").text for _ in range(4)] == ["41010 2"] * 4
        assert access.ledger.consecutive_refusals("openrouter") == 0
        for _ in range(3):
            with pytest.raises(ModelFailure, match="returned no answer"):
                strict.answer("line", "default")
        assert strict.ledger.consecutive_refusals("openrouter") == 3
    finally:
        access.close()
        strict.close()


def test_a_paid_call_with_no_answer_says_how_the_output_ended() -> None:
    """A paid call that yields no answer used to vanish: the provider log must say why."""
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    service = FakeService(amount=10)
    service.content = "Let me think step by step about the long"
    access = access_for(service, limits)
    try:
        with pytest.raises(ModelFailure, match="output ends: .*step by step about the long"):
            access.answer("2+2", "arith")
    finally:
        access.close()


def test_extra_request_fields_go_in_the_body_but_never_replace_the_core_fields() -> None:
    service = upstream(extra=(("provider", {"sort": "throughput"}),))
    body = service.body("2+2")
    assert body["provider"] == {"sort": "throughput"} and body["model"] == "openai/gpt-oss-120b"
    for name in ("model", "messages", "max_tokens"):
        with pytest.raises(ValueError, match="extra request fields"):
            upstream(extra=((name, "x"),))


def test_mpp_breaker_lets_exactly_one_trial_through_after_the_cooldown() -> None:
    clock = Clock(86_400 * 10)
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    ledger = SpendLedger(limits, clock, max_consecutive_refusals=1, refusal_cooldown=600, trial_timeout=300)
    service = FakeService(amount=10)
    service.reject_credentials = True
    accesses = [MppAccess(upstream(), [fake_method()], ledger, inner=httpx.MockTransport(service)) for _ in range(8)]

    def together(hold: bool = True) -> list[str]:
        """Every access asks at once; the one that gets to pay is held at the service until the others are done."""
        service.hold = threading.Event()
        if not hold:
            service.hold.set()
        start = threading.Barrier(len(accesses))
        results: list[str] = []

        def ask(access: MppAccess) -> None:
            start.wait(10)
            try:
                results.append(access.answer("2+2", "arith").text)
            except ModelFailure as failure:
                results.append(str(failure))

        threads = [threading.Thread(target=ask, args=(access,)) for access in accesses]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        while len(results) < len(accesses) - 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        service.hold.set()
        for thread in threads:
            thread.join(20)
        return results

    try:
        with pytest.raises(ModelFailure, match="refused"):
            accesses[0].answer("2+2", "arith")  # one refusal opens this breaker
        assert service.credentials == 1
        clock.now += 601
        results = together()
        assert service.credentials == 2 and ledger.spent_today == 20  # one trial was paid, not eight
        assert sum("one trial payment is under way" in r for r in results) == 7
        assert sum("refused the payment" in r for r in results) == 1
        # The trial was refused: open again for a whole cooldown, for everybody.
        assert all("in a row without delivering" in r for r in together()) and service.credentials == 2
        # Next cooldown the service delivers: one trial pays while the rest wait, and then it is closed.
        clock.now += 601
        service.reject_credentials = False
        results = together()
        assert service.credentials == 3 and results.count("4") == 1 and len(results) == 8
        assert together(hold=False) == ["4"] * 8 and service.credentials == 11
    finally:
        for access in accesses:
            access.close()


def test_mpp_breaker_trial_is_given_up_when_nothing_was_paid_or_its_caller_died() -> None:
    clock = Clock(86_400 * 10)
    limits = SpendLimits(daily_cap=100_000, per_call_max=500, session_deposit_cap=1_000)
    ledger = SpendLedger(limits, clock, max_consecutive_refusals=1, refusal_cooldown=600, trial_timeout=300)
    ledger.refused("openrouter")
    clock.now += 601
    ledger.admit("openrouter")  # a trial whose caller never reports back
    with pytest.raises(SpendRefused, match="trial payment is under way"):
        ledger.admit("openrouter")
    clock.now += 299
    with pytest.raises(SpendRefused, match="trial payment is under way"):
        ledger.admit("openrouter")
    clock.now += 2
    ledger.admit("openrouter")  # the dead trial timed out: one more may try, and only one
    with pytest.raises(SpendRefused):
        ledger.admit("openrouter")
    # A trial that ends without any credential (here: the price is over the per-call maximum) frees the slot.
    ledger.abandoned("openrouter")
    service = FakeService(amount=501)
    access = MppAccess(upstream(), [fake_method()], ledger, inner=httpx.MockTransport(service))
    try:
        for _ in range(2):
            with pytest.raises(ModelFailure, match="per-call maximum"):
                access.answer("2+2", "arith")
        assert ledger.consecutive_refusals("openrouter") == 1 and service.credentials == 0
    finally:
        access.close()
    with pytest.raises(ValueError, match="refusing to start"):
        SpendLedger(limits, trial_timeout=0)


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
    market.nodes["a"]._funds_check = lambda a, b, role: reads.append(a) or None  # type: ignore[func-returns-value]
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


# ---- the mid role ----------------------------------------------------------------------------


def mid_job(market: Market, **changes: Any) -> tuple[JobAuthorization, bytes]:
    return market.authorization(**{"mid_provider": ADDRESS["mid"], "max_price_mid": 1_000, "budget": 6_000, **changes})


def test_mid_provider_signs_a_mid_answer_over_both_commitments_and_decides_the_job() -> None:
    market = BackedMarket({"a": "4", "b": "5", "mid": "5", "trusted": "4"})
    auth, signature = mid_job(market)
    a, b, mid, trusted = (market.nodes[name] for name in ("a", "b", "mid", "trusted"))
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    forged = CommitReply(commit_b.job_key, commit_b.price, keccak256(b"later"), commit_b.signature)
    with pytest.raises(ProviderError) as refused:
        mid.mid(auth, signature, PROMPT, "arith", commit_a, forged)
    assert refused.value.code == "bad_commit" and market.access["mid"].calls == 0
    # Roles do not cross: the mid provider is not the job's trusted provider, nor the other way round.
    for node, call in ((mid, "trusted"), (trusted, "mid"), (a, "mid")):
        with pytest.raises(ProviderError) as refused:
            getattr(node, call)(auth, signature, PROMPT, "arith", commit_a, commit_b)
        assert refused.value.code == "role_not_offered"
    with pytest.raises(ProviderError) as refused:  # a job that names no mid provider has no mid answer
        mid.mid(*market.authorization(nonce=2), PROMPT, "arith", commit_a, commit_b)
    assert refused.value.code == "not_named"
    cheap, cheap_signature = mid_job(market, nonce=3, max_price_mid=1)
    with pytest.raises(ProviderError) as refused:
        mid.mid(cheap, cheap_signature, PROMPT, "arith", market.fake_commit("a", cheap), market.fake_commit("b", cheap))
    assert refused.value.code == "price_above_max"
    assert market.access["mid"].calls == 0

    reply = mid.mid(auth, signature, PROMPT, "arith", commit_a, commit_b)
    assert mid.mid(auth, signature, PROMPT, "arith", commit_a, commit_b) == reply and market.access["mid"].calls == 1
    job_key = auth.job_key()
    signed = mid_hash(job_key, reply.price, commit_a.commitment, commit_b.commitment, reply.answer_hash)
    assert valid_signature(ADDRESS["mid"], market.domain.digest(signed), reply.signature)
    as_trusted = trusted_hash(job_key, reply.price, commit_a.commitment, commit_b.commitment, reply.answer_hash)
    assert not valid_signature(ADDRESS["mid"], market.domain.digest(as_trusted), reply.signature)  # another message type
    with pytest.raises(ProviderError) as refused:
        mid.mid(auth, signature, PROMPT, "arith", commit_b, commit_a)
    assert refused.value.code == "already_answered"

    reveal_a, reveal_b = a.reveal(job_key, commit_b), b.reveal(job_key, commit_a)
    settlement = Settlement(
        auth, price_a=reveal_a.price, answer_hash_a=reveal_a.answer_hash, salt_a=reveal_a.salt,
        price_b=reveal_b.price, answer_hash_b=reveal_b.answer_hash, salt_b=reveal_b.salt,
        price_mid=reply.price, mid_hash=reply.answer_hash, caller_sig=signature, sig_a=reveal_a.signature,
        sig_b=reveal_b.signature, mid_sig=reply.signature,
    )  # fmt: skip
    (event,) = market.backend.submit([settlement]).settled
    assert event.outcome is Outcome.MID_DECIDED and event.decided_by == "mid"
    assert event.paid_mid == reply.price - reply.price * 200 // 20000 and event.paid_b > 0 and event.paid_a == 0
    assert event.paid(ADDRESS["mid"]) == event.paid_mid and event.paid(ADDRESS["x"]) == 0
    mid.refresh()
    a.refresh()
    assert mid.bid.snapshot("arith")["judged"] == 1 and a.bid.snapshot("arith")["judged"] == 1
    assert mid.bid.pass_rate("arith") > a.bid.pass_rate("arith")  # the mid provider was paid, A was not


def test_a_mid_provider_checks_the_contracts_mid_allowlist_before_any_model_call() -> None:
    market = BackedMarket({"a": "4", "b": "5", "mid": "5", "trusted": "4"})
    auth, signature = mid_job(market)
    commits = market.fake_commit("a", auth), market.fake_commit("b", auth)
    market.backend.set_mid_provider(ADDRESS["mid"], False)
    market.backend.set_trusted_provider(ADDRESS["mid"])  # the trusted allowlist is another list
    with pytest.raises(ProviderError) as refused:
        market.nodes["mid"].mid(auth, signature, PROMPT, "arith", *commits)
    assert refused.value.code == "job_not_backed" and "mid_provider_not_allowlisted" in refused.value.message
    assert market.access["mid"].calls == 0
    # The trusted provider checks the trusted allowlist, as before, and not the mid one.
    assert market.nodes["trusted"].trusted(auth, signature, PROMPT, "arith", *commits).answer == "4"
    market.backend.set_mid_provider(ADDRESS["mid"])
    assert market.nodes["mid"].mid(auth, signature, PROMPT, "arith", *commits).answer == "5"
    check = JobCheck(market.backend)
    assert check(auth, 0, "mid") is None and check(market.authorization(nonce=5)[0], 0, "mid") == "mid_provider_not_allowlisted"
    market.backend.set_trusted_provider(ADDRESS["trusted"], False)
    assert check(auth, 0, "mid") == check(auth, 0) == "trusted_provider_not_allowlisted"


def test_watcher_builds_post_mid_answer_before_the_answer_window_ends() -> None:
    market = Market({"a": "4", "b": "5", "mid": "5"})
    market.clock.now = 100.0
    auth, signature = mid_job(market)
    a, b, mid = market.nodes["a"], market.nodes["b"], market.nodes["mid"]
    commit_a, commit_b = a.commit(auth, signature, PROMPT, "arith"), b.commit(auth, signature, PROMPT, "arith")
    reply = mid.mid(auth, signature, PROMPT, "arith", commit_a, commit_b)
    mid._trusted_window = lambda: 400  # T = 1300 + 400 = 1700, before the expiry (2000)
    market.clock.now = 1_399.0
    assert mid.watch() == []
    market.clock.now = 1_400.0
    (alert,) = mid.watch()
    assert alert.function == "postMidAnswer" and alert.deadline == 1_700 and alert.sender is None
    assert alert.data[:4] == POST_MID_ANSWER != POST_TRUSTED_ANSWER and "postMidAnswer" in alert.text()
    fields = decode(POST_TRUSTED_TYPES, alert.data[4:])
    assert fields[1:] == (reply.price, commit_a.commitment, commit_b.commitment, reply.answer_hash, reply.signature)
    # What the alert asks for is what the contract takes: once posted, the answer is on record.
    market.backend._trusted_window = 400
    market.backend.post_mid_answer(auth, *fields[1:])
    on_record = market.backend.posted_evidence(auth.job_key())
    assert on_record.mid_answer == mid_hash(auth.job_key(), *fields[1:5]) and on_record.trusted_answer == bytes(32)
    assert mid.watch() == []  # raised once


def test_http_server_serves_the_mid_endpoint_to_the_mid_provider_only() -> None:
    market = Market({"a": "4", "b": "5", "mid": "5", "trusted": "4"})
    http = {name: TestClient(create_provider_app(node)) for name, node in market.nodes.items()}
    clients = {
        name: ProviderClient("http://provider", client, token=market.nodes[name].access_token)
        for name, client in http.items()
    }
    assert clients["mid"].info().roles == ("mid",)
    auth, signature = mid_job(market)
    commit_a = clients["a"].commit(auth, signature, PROMPT, "arith")
    commit_b = clients["b"].commit(auth, signature, PROMPT, "arith")
    reply = clients["mid"].mid(auth, signature, PROMPT, "arith", commit_a, commit_b)
    assert reply.answer == "5" and reply.job_key == auth.job_key()
    signed = mid_hash(auth.job_key(), reply.price, commit_a.commitment, commit_b.commitment, reply.answer_hash)
    assert valid_signature(ADDRESS["mid"], market.domain.digest(signed), reply.signature)
    with pytest.raises(ProtocolError) as refused:
        clients["trusted"].mid(auth, signature, PROMPT, "arith", commit_a, commit_b)
    assert refused.value.code == "role_not_offered"
    assert http["mid"].post("/v1/mid", json={}).status_code == 401  # no token, no work
    bearer = {"Authorization": f"Bearer {market.nodes['mid'].access_token}"}
    body = {"authorization": auth.to_json(), "caller_signature": to_hex(signature), "prompt": PROMPT, "task_class": "arith"}
    assert http["mid"].post("/v1/mid", json=body, headers=bearer).json()["error"]["code"] == "bad_request"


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
