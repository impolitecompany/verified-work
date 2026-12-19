"""The settlement message formats and the two settlement backends.

The in-memory backend is checked rule by rule against what WorkSettlement.sol does; the chain
backend is checked against a scripted JSON-RPC node: it may only read, simulate and return unsigned
transactions.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from eth_abi import decode, encode
from eth_account.messages import encode_typed_data

from vw_client.caller import (
    CallerAccount,
    CallerError,
    decode_job_settled,
    encode_job_settled,
    find_settlement,
    verify_settlement,
    voucher_typed_data,
)
from vw_client.canonical import answer_hash, keccak256, task_class_id
from vw_client.settlement import (
    SETTLEMENT_ABI_TYPE,
    ZERO32,
    Domain,
    JobAuthorization,
    JobSettled,
    LocalSigner,
    Outcome,
    Reason,
    Settlement,
    authorization_typed_data,
    budget_for,
    commit_hash,
    commitment_of,
    expected_event,
    from_hex,
    mid_hash,
    reveal_hash,
    to_hex,
    trusted_hash,
    valid_signature,
    word,
)
from vw_client.settlement_backend import (
    MID_ANSWER_POSTED_TOPIC,
    POST_MID_ANSWER,
    POST_REVEAL,
    POST_REVEAL_TYPES,
    POST_TRUSTED_ANSWER,
    POST_TRUSTED_TYPES,
    POSTED_EVIDENCE,
    PULL_AND_SETTLE,
    PULL_REQUEST_ABI_TYPE,
    REJECTED_SELECTOR,
    SETTLE,
    ChainSettlement,
    MemorySettlement,
    PostedAnswer,
    RpcError,
    SettlementError,
    SettlementRejected,
    encode_answer_posted,
    post_mid_answer_calldata,
    post_reveal_calldata,
    post_trusted_answer_calldata,
    selector,
    voucher_digest,
)

TOKEN = bytes.fromhex("20c0000000000000000000006a37da5c996874be")
KEYS = {name: LocalSigner(keccak256(f"test-{name}".encode())) for name in ("caller", "a", "b", "mid", "trusted", "treasury", "other")}
ADDRESS = {name: signer.address for name, signer in KEYS.items()}
WINDOW = 300


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def market(clock: Clock | None = None, credit: int = 1_000_000) -> MemorySettlement:
    backend = MemorySettlement(treasury=ADDRESS["treasury"], fee_bps=200, trusted_window=WINDOW, clock=clock or Clock())
    backend.set_token_allowed(TOKEN)
    backend.set_trusted_provider(ADDRESS["trusted"])
    backend.set_mid_provider(ADDRESS["mid"])
    if credit:
        backend.deposit(ADDRESS["caller"], TOKEN, credit)
    return backend


def authorization(**changes: Any) -> JobAuthorization:
    """A job without a middle rung; `with_mid()` is the same job with one."""
    values: dict[str, Any] = {
        "caller": ADDRESS["caller"], "nonce": 1, "token": TOKEN, "provider_a": ADDRESS["a"],
        "provider_b": ADDRESS["b"], "mid_provider": bytes(20), "trusted_provider": ADDRESS["trusted"],
        "task_class": task_class_id("arith"), "spec_hash": keccak256(b"2+2"), "max_price_a": 1_000,
        "max_price_b": 1_000, "max_price_mid": 0, "max_price_trusted": 20_000,
        "max_fee_bps": 200, "max_flat_fee": 0, "budget": 25_000, "reveal_deadline": 1_300, "expiry": 2_000,
    }  # fmt: skip
    values.update(changes)
    return JobAuthorization(**values)


def with_mid(**changes: Any) -> JobAuthorization:
    return authorization(**{"mid_provider": ADDRESS["mid"], "max_price_mid": 5_000, "budget": 30_000, **changes})


def build(
    domain: Domain,
    auth: JobAuthorization,
    *,
    a: str | None = "4",
    b: str | None = "4",
    trusted: str | None = None,
    mid: str | None = None,
    price: int = 1_000,
    trusted_price: int = 20_000,
    mid_price: int = 5_000,
    withhold: tuple[str, ...] = (),
) -> Settlement:
    """A fully signed settlement. `a`/`b` None: that provider committed but did not reveal. `withhold`:
    the settler leaves that provider's reveal out and presents only its commit, for the same commitment."""
    job_key = auth.job_key()
    salts = {"a": keccak256(b"salt-a"), "b": keccak256(b"salt-b")}
    hidden = {"a": answer_hash(a or "hidden a"), "b": answer_hash(b or "hidden b")}
    commitments = {side: commitment_of(job_key, ADDRESS[side], hidden[side], salts[side]) for side in ("a", "b")}
    fields: dict[str, Any] = {"caller_sig": KEYS["caller"].sign_digest(domain.digest(job_key))}
    for side, other, text in (("a", "b", a), ("b", "a", b)):
        if text is None or side in withhold:
            struct = commit_hash(job_key, ADDRESS[side], price, commitments[side])
            fields[f"commitment_{side}"] = commitments[side]
        else:
            struct = reveal_hash(job_key, ADDRESS[side], price, hidden[side], salts[side], commitments[other])
            fields[f"answer_hash_{side}"] = hidden[side]
            fields[f"salt_{side}"] = salts[side]
        fields[f"price_{side}"] = price
        fields[f"sig_{side}"] = KEYS[side].sign_digest(domain.digest(struct))
    if mid is not None:
        digest = answer_hash(mid)
        struct = mid_hash(job_key, mid_price, commitments["a"], commitments["b"], digest)
        fields |= {"price_mid": mid_price, "mid_hash": digest, "mid_sig": KEYS["mid"].sign_digest(domain.digest(struct))}
    if trusted is not None:
        digest = answer_hash(trusted)
        struct = trusted_hash(job_key, trusted_price, commitments["a"], commitments["b"], digest)
        fields |= {
            "price_trusted": trusted_price,
            "trusted_hash": digest,
            "trusted_sig": KEYS["trusted"].sign_digest(domain.digest(struct)),
        }
    return Settlement(auth, **fields)


# ---- message formats ----------------------------------------------------------------------


def test_authorization_digest_equals_the_eip712_encoding_of_its_typed_data() -> None:
    domain = Domain(42431, bytes.fromhex("11" * 20))
    auth = authorization()
    signable = encode_typed_data(full_message=authorization_typed_data(domain, auth))
    assert keccak256(b"\x19\x01" + signable.header + signable.body) == domain.digest(auth.job_key())
    assert signable.header == domain.separator()
    assert signable.body == auth.job_key()


def test_voucher_digest_equals_the_eip712_encoding_of_its_typed_data() -> None:
    backend = market()
    descriptor = backend.open_channel(ADDRESS["caller"], TOKEN, 500)
    signable = encode_typed_data(full_message=voucher_typed_data(descriptor, 123, backend.chain_id))
    digest = keccak256(b"\x19\x01" + signable.header + signable.body)
    assert digest == voucher_digest(descriptor.channel_id(backend.chain_id), 123, backend.chain_id)


def test_job_request_digest_equals_the_eip712_encoding_of_its_typed_data_and_is_no_settlement_message() -> None:
    from vw_client.provider_protocol import JobRequest

    domain = Domain(42431, bytes.fromhex("11" * 20))
    account = CallerAccount(KEYS["caller"], domain)
    request = JobRequest.of(account.address, "What is 2 + 2?", "arith", 1_800_000_000)
    signable = encode_typed_data(full_message=account.request_typed_data("What is 2 + 2?", "arith", 1_800_000_000))
    digest = keccak256(b"\x19\x01" + signable.header + signable.body)
    assert digest == request.digest(domain)
    assert signable.header != domain.separator()  # the market domain, never the contract's
    signed = account.sign_request("What is 2 + 2?", "arith", 1_800_000_000)
    assert signed["issued_at"] == "1800000000"
    assert valid_signature(account.address, digest, from_hex(signed["signature"]))
    # Every field is bound: another prompt, class, time or caller is another message.
    others = [
        JobRequest.of(account.address, "What is 2 + 3?", "arith", 1_800_000_000),
        JobRequest.of(account.address, "What is 2 + 2?", "trace", 1_800_000_000),
        JobRequest.of(account.address, "What is 2 + 2?", "arith", 1_800_000_001),
        JobRequest.of(ADDRESS["a"], "What is 2 + 2?", "arith", 1_800_000_000),
    ]
    assert len({other.digest(domain) for other in others} | {digest}) == 5


def test_signatures_are_low_s_and_bound_to_the_signer() -> None:
    digest = keccak256(b"message")
    signature = KEYS["a"].sign_digest(digest)
    assert len(signature) == 65 and signature[64] in (27, 28)
    assert valid_signature(ADDRESS["a"], digest, signature)
    assert not valid_signature(ADDRESS["b"], digest, signature)
    assert not valid_signature(ADDRESS["a"], keccak256(b"another"), signature)
    high_s = signature[:32] + (0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141 - int.from_bytes(signature[32:64], "big")).to_bytes(32, "big") + bytes([55 - signature[64]])  # fmt: skip
    assert not valid_signature(ADDRESS["a"], digest, high_s)
    assert not valid_signature(ADDRESS["a"], digest, b"")
    assert "test-a" not in repr(KEYS["a"]) and KEYS["a"]._account.key.hex() not in repr(KEYS["a"])


def test_json_round_trips() -> None:
    backend = market()
    settlement = build(backend.domain, authorization(), a="4", b="5", trusted="4")
    assert Settlement.from_json(settlement.to_json()) == settlement
    laddered = build(backend.domain, with_mid(), a="4", b="5", mid="7", trusted="4")
    assert Settlement.from_json(laddered.to_json()) == laddered
    with pytest.raises(KeyError):  # a settlement stored for the contract before the mid rung is not this format
        Settlement.from_json({k: v for k, v in settlement.to_json().items() if k not in ("price_mid", "mid_hash", "mid_sig")})
    assert JobAuthorization.from_json(authorization().to_json()) == authorization()
    with pytest.raises(ValueError):
        JobAuthorization.from_json(authorization().to_json() | {"nonce": "-1"})
    with pytest.raises(ValueError):
        JobAuthorization.from_json(authorization().to_json() | {"caller": "0x1234"})


# ---- the in-memory mirror -----------------------------------------------------------------


def test_agreement_pays_both_providers_and_the_fee() -> None:
    backend = market()
    result = backend.submit([build(backend.domain, authorization())])
    (event,) = result.settled
    assert (event.outcome, event.flags) == (Outcome.AGREED, 15)
    assert (event.paid_a, event.paid_b, event.paid_trusted, event.fee) == (990, 990, 0, 40)
    assert backend.credit_of(TOKEN, ADDRESS["caller"]) == 1_000_000 - 2_020
    assert backend.credit_of(TOKEN, ADDRESS["a"]) == backend.credit_of(TOKEN, ADDRESS["b"]) == 990
    assert backend.credit_of(TOKEN, ADDRESS["treasury"]) == 40
    assert backend.total_credit(TOKEN) == 1_000_000
    assert backend.is_nonce_used(ADDRESS["caller"], 1)
    assert backend.settled_event(authorization().job_key()) == event


def test_the_flat_fee_is_charged_once_on_every_outcome_that_pays_and_never_above_what_the_caller_signed() -> None:
    clock = Clock()
    backend = market(clock)
    backend.set_flat_fee(2_500)
    with pytest.raises(SettlementError, match="FlatFeeTooHigh"):
        backend.set_flat_fee(10_001)
    # The caller signed for less: rejected before anything else about the outcome is looked at.
    refused = backend.submit([build(backend.domain, authorization(max_flat_fee=2_499))]).rejected[0]
    assert refused.reason is Reason.FLAT_FEE_ABOVE_MAX and int(refused.reason) == 26
    (event,) = backend.submit([build(backend.domain, authorization(max_flat_fee=2_500))]).settled
    assert (event.paid_a, event.paid_b, event.fee, event.flat_fee, event.charged) == (990, 990, 2_540, 2_500, 4_520)
    assert backend.credit_of(TOKEN, ADDRESS["treasury"]) == 2_540
    assert budget_for([1_000, 1_000], 200, 2_500) == 4_520 == event.charged
    verify_settlement(authorization(max_flat_fee=2_500), event)
    with pytest.raises(CallerError, match="flat fee"):
        verify_settlement(authorization(max_flat_fee=2_500), replace(event, flat_fee=2_501))
    assert decode_job_settled(encode_job_settled(event, backend.address)) == event
    # It counts toward the budget.
    tight = authorization(nonce=2, max_flat_fee=2_500, budget=4_519)
    assert backend.submit([build(backend.domain, tight)]).rejected[0].reason is Reason.OVER_BUDGET
    # Once per job, whoever is paid: here the trusted provider and A.
    escalated = authorization(nonce=3, max_flat_fee=9_999, budget=30_000)
    (event,) = backend.submit([build(backend.domain, escalated, a="4", b="5", trusted="4")]).settled
    assert (event.fee, event.flat_fee) == (420 + 2_500, 2_500)
    # An unresolved job pays nobody and costs nothing, flat fee included.
    nobody = authorization(nonce=4, max_flat_fee=2_500)
    clock.now = 1_300 + WINDOW
    (event,) = backend.submit([build(backend.domain, nobody, a="4", b="5")]).settled
    assert event.outcome is Outcome.UNRESOLVED and (event.charged, event.flat_fee) == (0, 0)
    # A caller refuses to sign for a larger flat fee than it allowed.
    caller = CallerAccount(KEYS["caller"], backend.domain)
    asked = {"prompt": "2+2", "task_class": "arith", "token": TOKEN, "budget": 25_000, "max_fee_bps": 200, "latest_expiry": 2_000}
    caller.check(authorization(max_flat_fee=2_500), max_flat_fee=2_500, **asked)
    with pytest.raises(CallerError, match="larger flat fee"):
        caller.check(authorization(max_flat_fee=2_501), max_flat_fee=2_500, **asked)


def test_deposit_caps_refuse_money_coming_in_and_nothing_else() -> None:
    backend = market()  # the caller already holds 1,000,000
    assert (backend.max_credit_per_account(), backend.max_total_per_token()) == (0, 0)  # zero: no cap
    backend.set_caps(1_000_500, 1_002_000)
    backend.deposit(ADDRESS["caller"], TOKEN, 500)
    with pytest.raises(SettlementError, match="AccountCapExceeded"):
        backend.deposit(ADDRESS["caller"], TOKEN, 1)
    backend.deposit(b"\x5a" * 20, TOKEN, 1_500)
    with pytest.raises(SettlementError, match="TotalCapExceeded"):
        backend.deposit(b"\x5a" * 20, TOKEN, 1)
    assert backend.total_credit(TOKEN) == 1_002_000
    # A voucher that does not fit is refused whole and stays redeemable: the channel is untouched.
    descriptor = backend.open_channel(ADDRESS["mid"], TOKEN, 10_000)
    channel_id = descriptor.channel_id(backend.chain_id)

    def voucher(amount: int) -> bytes:
        return KEYS["mid"].sign_digest(voucher_digest(channel_id, amount, backend.chain_id))

    with pytest.raises(SettlementError, match="TotalCapExceeded"):
        backend.pull(descriptor, 100, voucher(100))
    backend.set_caps(1_000_500, 0)
    assert backend.pull(descriptor, 100, voucher(100)) == 100 and backend.credit_of(TOKEN, ADDRESS["mid"]) == 100
    # Settlements move credit that is already inside: caps do not apply to them.
    backend.set_caps(1, 1)
    (event,) = backend.submit([build(backend.domain, authorization())]).settled
    assert event.outcome is Outcome.AGREED and backend.total_credit(TOKEN) == 1_002_100
    # The chain backend reads the same views.
    chain = ChainSettlement(Node(31337, backend), backend.address)
    assert (chain.max_credit_per_account(), chain.max_total_per_token(), chain.total_credit(TOKEN)) == (1, 1, 1_002_100)
    assert chain.flat_fee() == 0


def test_governance_reads_are_held_only_when_the_reader_asks_for_it() -> None:
    backend = market()
    node = Node(31337, backend)
    chain = ChainSettlement(node, backend.address)
    calls = lambda: node.methods.count("eth_call")
    before = calls()
    chain.fee_bps(), chain.fee_bps()
    assert calls() == before + 2  # off by default: every read goes to the node
    chain.governance_cache_seconds = 60
    chain.fee_bps(), chain.fee_bps(), chain.flat_fee(), chain.flat_fee()
    assert calls() == before + 4  # one read each, then held
    chain._governance = {key: (at - 61, value) for key, (at, value) in chain._governance.items()}
    chain.fee_bps()
    assert calls() == before + 5  # read again once the hold is over


def test_a_posted_answer_is_read_back_whole_from_its_event() -> None:
    backend = market()
    auth = with_mid()
    settlement = build(backend.domain, auth, a="4", b="5", mid="6", trusted="4")
    a, b = settlement.commitments()
    assert backend.posted_answer(auth.job_key(), "mid") is None
    backend.post_mid_answer(auth, settlement.price_mid, a, b, settlement.mid_hash, settlement.mid_sig)
    backend.post_trusted_answer(auth, settlement.price_trusted, a, b, settlement.trusted_hash, settlement.trusted_sig)
    mid = backend.posted_answer(auth.job_key(), "mid")
    trusted = backend.posted_answer(auth.job_key(), "trusted")
    assert mid == PostedAnswer(settlement.price_mid, a, b, settlement.mid_hash, settlement.mid_sig)
    assert trusted == PostedAnswer(settlement.price_trusted, a, b, settlement.trusted_hash, settlement.trusted_sig)
    assert mid_hash(auth.job_key(), *mid[:4]) == backend.posted_evidence(auth.job_key()).mid_answer
    # The chain backend finds it with one eth_getLogs on the event's topic and the job key.
    asked: list[Any] = []

    def rpc(method: str, params: list[Any]) -> Any:
        if method == "eth_chainId":
            return hex(42431)
        if method == "eth_blockNumber":
            return hex(1_000_000)
        assert method == "eth_getLogs", method
        asked.append(params[0])
        role = "mid" if params[0]["topics"][0] == to_hex(MID_ANSWER_POSTED_TOPIC) else "trusted"
        found = backend.posted_answer(from_hex(params[0]["topics"][1], 32), role)
        stray = {"address": "0x" + "99" * 20, "topics": params[0]["topics"], "data": "0x00"}
        return [stray] if found is None else [
            encode_answer_posted(role, auth.job_key(), ADDRESS[role], found) | {"address": params[0]["address"]}, stray,
        ]  # fmt: skip

    chain = ChainSettlement(rpc, backend.address)
    assert chain.posted_answer(auth.job_key(), "mid") == mid and chain.posted_answer(auth.job_key(), "trusted") == trusted
    assert chain.posted_answer(keccak256(b"another job"), "mid") is None
    assert asked[0]["fromBlock"] == hex(1_000_000 - 99_000) and asked[0]["toBlock"] == hex(1_000_000)  # under 100,000
    assert asked[0]["topics"] == [to_hex(MID_ANSWER_POSTED_TOPIC), to_hex(auth.job_key())]


def test_disagreement_pays_the_trusted_provider_and_only_the_matching_provider() -> None:
    backend = market()
    (event,) = backend.submit([build(backend.domain, authorization(), a="4", b="5", trusted="4")]).settled
    assert event.outcome is Outcome.ESCALATED and event.flags == 0b0111
    assert (event.paid_a, event.paid_b, event.paid_trusted, event.fee) == (990, 0, 19_800, 420)
    assert event.final_hash == answer_hash("4")
    assert backend.credit_of(TOKEN, ADDRESS["b"]) == 0


def test_unresolved_costs_nothing_and_needs_the_trusted_window() -> None:
    clock = Clock()
    backend = market(clock)
    settlement = build(backend.domain, authorization(), a="4", b="5")
    assert backend.submit([settlement]).rejected[0].reason is Reason.TRUSTED_WINDOW_NOT_OVER
    clock.now = 1_300 + WINDOW
    (event,) = backend.submit([settlement]).settled
    assert event.outcome is Outcome.UNRESOLVED and event.charged == 0 and event.final_hash == ZERO32
    assert backend.credit_of(TOKEN, ADDRESS["caller"]) == 1_000_000


def test_a_missing_reveal_waits_for_the_reveal_deadline() -> None:
    clock = Clock()
    backend = market(clock)
    settlement = build(backend.domain, authorization(), a="4", b=None, trusted="4")
    assert backend.submit([settlement]).rejected[0].reason is Reason.REVEAL_DEADLINE_NOT_REACHED
    clock.now = 1_300
    (event,) = backend.submit([settlement]).settled
    assert event.flags == 0b0101 and event.paid_b == 0 and event.paid_a == 990


@pytest.mark.parametrize(
    ("change", "kwargs", "reason"),
    [
        ({"expiry": 1_000}, {}, Reason.EXPIRED),
        ({"provider_b": ADDRESS["a"]}, {}, Reason.PARTIES_NOT_DISTINCT),
        ({"max_fee_bps": 199}, {}, Reason.FEE_ABOVE_MAX),
        ({}, {"trusted": "4"}, Reason.UNNEEDED_TRUSTED_ANSWER),
        ({"max_price_a": 999}, {}, Reason.PRICE_ABOVE_MAX),
        ({"max_price_trusted": 19_999}, {"b": "5", "trusted": "4"}, Reason.PRICE_ABOVE_MAX),
        ({"budget": 2_019}, {}, Reason.OVER_BUDGET),
    ],
)
def test_rejections_before_storage(change: dict[str, Any], kwargs: dict[str, Any], reason: Reason) -> None:
    backend = market()
    result = backend.submit([build(backend.domain, authorization(**change), **kwargs)])
    assert [r.reason for r in result.rejected] == [reason] and not result.settled
    assert backend.total_credit(TOKEN) == backend.credit_of(TOKEN, ADDRESS["caller"])


def test_signature_rejections() -> None:
    backend = market()
    good = build(backend.domain, authorization(), a="4", b="5", trusted="4")
    other = KEYS["other"].sign_digest(keccak256(b"x"))
    cases = {
        Reason.BAD_CALLER_SIGNATURE: {"caller_sig": other},
        Reason.BAD_SIGNATURE_A: {"sig_a": other},
        Reason.BAD_SIGNATURE_B: {"sig_b": other},
        Reason.BAD_TRUSTED_SIGNATURE: {"price_trusted": 19_999},
    }
    for reason, change in cases.items():
        broken = Settlement(**{**good.__dict__, **change})
        assert backend.submit([broken]).rejected[0].reason is reason
    backend.set_trusted_provider(ADDRESS["trusted"], False)
    assert backend.submit([good]).rejected[0].reason is Reason.TRUSTED_PROVIDER_NOT_ALLOWED


def test_a_provider_that_changes_its_answer_after_the_trusted_answer_is_not_paid() -> None:
    """The trusted provider signed both commitments. B reveals the trusted answer under a new commitment:
    the trusted signature no longer matches, so the settlement is rejected."""
    backend = market()
    auth = authorization()
    honest = build(backend.domain, auth, a="4", b="5", trusted="4")
    job_key = auth.job_key()
    salt = keccak256(b"new salt")
    copied = answer_hash("4")
    commitment_a = commitment_of(job_key, ADDRESS["a"], honest.answer_hash_a, honest.salt_a)
    cheat = Settlement(
        **{
            **honest.__dict__,
            "answer_hash_b": copied,
            "salt_b": salt,
            "sig_b": KEYS["b"].sign_digest(
                backend.domain.digest(reveal_hash(job_key, ADDRESS["b"], 1_000, copied, salt, commitment_a))
            ),
        }
    )
    reasons = {r.reason for r in backend.submit([cheat]).rejected}
    assert reasons <= {Reason.BAD_SIGNATURE_A, Reason.BAD_TRUSTED_SIGNATURE, Reason.UNNEEDED_TRUSTED_ANSWER} and reasons


def test_a_job_with_a_provider_that_never_committed_cannot_be_settled() -> None:
    backend = market()
    partial = build(backend.domain, authorization(), a="4", b=None, trusted="4")
    clock_past = Settlement(**{**partial.__dict__, "commitment_b": ZERO32})
    backend._clock = Clock(1_300)
    assert backend.submit([clock_past]).rejected[0].reason is Reason.ZERO_COMMITMENT


def test_nonce_credit_and_strict_batches() -> None:
    backend = market(credit=3_000)
    first = build(backend.domain, authorization())
    second = build(backend.domain, authorization(nonce=2))
    result = backend.submit([first, first, second])
    assert len(result.settled) == 1
    assert [r.reason for r in result.rejected] == [Reason.NONCE_USED, Reason.INSUFFICIENT_CREDIT]
    assert not backend.is_nonce_used(ADDRESS["caller"], 2)

    strict = market(credit=3_000)
    with pytest.raises(SettlementRejected) as rejected:
        strict.submit([first, second], strict=True)
    assert rejected.value.reason is Reason.INSUFFICIENT_CREDIT
    assert strict.credit_of(TOKEN, ADDRESS["caller"]) == 3_000 and not strict.is_nonce_used(ADDRESS["caller"], 1)


def signed_commit(backend: MemorySettlement, auth: JobAuthorization, side: str, text: str) -> tuple[bytes, bytes]:
    job_key = auth.job_key()
    commitment = commitment_of(job_key, ADDRESS[side], answer_hash(text), keccak256(f"salt-{side}".encode()))
    return commitment, KEYS[side].sign_digest(backend.domain.digest(commit_hash(job_key, ADDRESS[side], 1_000, commitment)))


def test_posted_reveal_blocks_a_settlement_that_claims_that_commitment_missing() -> None:
    clock = Clock()
    backend = market(clock)
    auth = authorization()
    full = build(backend.domain, auth, a="4", b="5", trusted="5")
    job_key = auth.job_key()
    commitment_a, commit_a = signed_commit(backend, auth, "a", "4")
    commitment_b, commit_b = signed_commit(backend, auth, "b", "5")
    post = (auth, 1_000, full.answer_hash_a, full.salt_a, 1_000, commitment_b, full.sig_a)
    with pytest.raises(SettlementError, match="NotAProvider"):
        backend.post_reveal(ADDRESS["other"], *post, commit_a, commit_b)
    with pytest.raises(SettlementError, match="InvalidEvidence"):  # the poster's own commit signature is required
        backend.post_reveal(ADDRESS["a"], *post, commit_b, commit_b)
    with pytest.raises(SettlementError, match="InvalidEvidence"):
        backend.post_reveal(ADDRESS["a"], *post, commit_a, commit_a)
    backend.post_reveal(ADDRESS["a"], *post, commit_a, commit_b)
    assert backend.posted_evidence(job_key) == (commitment_a, bytes(32), bytes(32), bytes(32))

    clock.now = 1_300
    hiding = build(backend.domain, auth, a="4", b="5", trusted="5", withhold=("a",))
    assert hiding.commitment_a == commitment_a and hiding.answer_hash_a == bytes(32)
    assert backend.submit([hiding]).rejected[0].reason is Reason.EVIDENCE_CONTRADICTS
    # Evidence is keyed by commitment: a settlement that uses another commitment A signed is not affected.
    other = build(backend.domain, auth, a=None, b="5", trusted="5")
    assert other.commitment_a != commitment_a
    snapshot = backend._snapshot()
    assert len(backend.submit([other]).settled) == 1
    backend._restore(snapshot)
    with pytest.raises(SettlementError, match="InvalidEvidence"):
        backend.clear_evidence(auth)  # only once the nonce is used
    assert len(backend.submit([full]).settled) == 1
    assert backend.posted_evidence(job_key)[0] == commitment_a  # settlement does not clear it
    backend.clear_evidence(auth)
    assert backend.posted_evidence(job_key) == (bytes(32), bytes(32), bytes(32), bytes(32))

    late = market(clock)
    with pytest.raises(SettlementError, match="RevealDeadlinePassed"):
        late.post_reveal(ADDRESS["a"], *post, commit_a, commit_b)


def test_a_trusted_answer_counts_after_its_window_only_if_it_was_posted_in_time() -> None:
    clock = Clock()
    backend = market(clock)
    auth = authorization()  # reveal deadline 1300, window 300: T = 1600, expiry 2000
    answered = build(backend.domain, auth, a="4", b="5", trusted="5")
    unresolved = build(backend.domain, auth, a="4", b="5")
    commitment_a, _ = signed_commit(backend, auth, "a", "4")
    commitment_b, _ = signed_commit(backend, auth, "b", "5")
    post = (auth, 20_000, commitment_a, commitment_b, answered.trusted_hash, answered.trusted_sig)

    clock.now = 1_599  # before T: the answer settles without being posted, and unresolved is too early
    assert backend.submit([unresolved]).rejected[0].reason is Reason.TRUSTED_WINDOW_NOT_OVER
    snapshot = backend._snapshot()
    assert len(backend.submit([answered]).settled) == 1
    backend._restore(snapshot)

    clock.now = 1_600  # at T, not posted: the answer is late, and only unresolved remains
    assert backend.submit([answered]).rejected[0].reason is Reason.TRUSTED_ANSWER_LATE
    with pytest.raises(SettlementError, match="TrustedWindowPassed"):
        backend.post_trusted_answer(*post)
    snapshot = backend._snapshot()
    (event,) = backend.submit([unresolved]).settled
    assert event.outcome is Outcome.UNRESOLVED and event.charged == 0
    backend._restore(snapshot)

    clock.now = 1_500  # posted in time: from T on that answer, and only it, settles; unresolved is closed
    with pytest.raises(SettlementError, match="InvalidEvidence"):
        backend.post_trusted_answer(auth, 20_000, commitment_a, commitment_b, answered.trusted_hash, answered.sig_a)
    with pytest.raises(SettlementError, match="InvalidEvidence"):
        backend.post_trusted_answer(auth, 20_001, commitment_a, commitment_b, answered.trusted_hash, answered.trusted_sig)
    backend.set_trusted_provider(ADDRESS["trusted"], False)
    with pytest.raises(SettlementError, match="InvalidEvidence"):
        backend.post_trusted_answer(*post)
    backend.set_trusted_provider(ADDRESS["trusted"])
    backend.post_trusted_answer(*post)
    assert backend.posted_evidence(auth.job_key()).trusted_answer == trusted_hash(auth.job_key(), 20_000, commitment_a, commitment_b, answered.trusted_hash)
    clock.now = 1_700
    assert backend.submit([unresolved]).rejected[0].reason is Reason.TRUSTED_ANSWER_POSTED
    another = build(backend.domain, auth, a="4", b="5", trusted="4")  # a second answer the provider signed: not the posted one
    assert backend.submit([another]).rejected[0].reason is Reason.TRUSTED_ANSWER_POSTED
    (event,) = backend.submit([answered]).settled
    assert event.outcome is Outcome.ESCALATED and event.paid_trusted == 19_800
    with pytest.raises(SettlementRejected):
        backend.post_trusted_answer(*post) if clock.now < 1_600 else backend.settle(answered)
    assert [int(Reason.TRUSTED_ANSWER_LATE), int(Reason.TRUSTED_ANSWER_POSTED)] == [18, 19]


def test_the_mid_provider_decides_when_it_sides_with_a_revealed_answer() -> None:
    backend = market()
    auth = with_mid()
    (event,) = backend.submit([build(backend.domain, auth, a="4", b="5", mid="5")]).settled
    assert event.outcome is Outcome.MID_DECIDED and int(event.outcome) == 3 and event.decided_by == "mid"
    assert event.flags == 0b110011 | 0b1000 and event.final_hash == answer_hash("5")  # both revealed, B and mid match
    assert (event.paid_a, event.paid_b, event.paid_mid, event.paid_trusted, event.fee) == (0, 990, 4_950, 0, 120)
    assert event.charged == 6_060 and event.mid_provider == ADDRESS["mid"]
    assert backend.credit_of(TOKEN, ADDRESS["mid"]) == 4_950 and backend.credit_of(TOKEN, ADDRESS["trusted"]) == 0
    assert backend.total_credit(TOKEN) == 1_000_000
    verify_settlement(auth, event, answer="5")
    assert decode_job_settled(encode_job_settled(event, backend.address)) == event
    with pytest.raises(CallerError):  # a mid payment the event's flags do not back
        verify_settlement(auth, JobSettled(**{**event.__dict__, "flags": event.flags & ~32}))


def test_a_mid_answer_that_matches_neither_goes_to_the_trusted_provider_and_is_carried() -> None:
    clock = Clock()
    backend = market(clock)
    auth = with_mid()
    alone = build(backend.domain, auth, a="4", b="5", mid="7")
    # Matching neither, the mid answer decides nothing: without a trusted answer the job is unresolved, later.
    assert backend.submit([alone]).rejected[0].reason is Reason.TRUSTED_WINDOW_NOT_OVER
    both = build(backend.domain, auth, a="4", b="5", mid="7", trusted="4")
    (event,) = backend.submit([both]).settled
    assert event.outcome is Outcome.ESCALATED and event.decided_by == "trusted" and event.flags == 0b010111
    assert (event.paid_a, event.paid_b, event.paid_mid, event.paid_trusted) == (990, 0, 0, 19_800)

    # A mid answer equal to the trusted one is paid too, though it matched no low-cost answer.
    backend = market(clock)
    (event,) = backend.submit([build(backend.domain, auth, a="4", b="5", mid="7", trusted="7")]).settled
    assert event.outcome is Outcome.ESCALATED and event.flags == 0b110011
    assert (event.paid_a, event.paid_b, event.paid_mid, event.paid_trusted) == (0, 0, 4_950, 19_800)

    # A trusted answer wins over a mid answer that would have decided.
    backend = market(clock)
    (event,) = backend.submit([build(backend.domain, auth, a="4", b="5", mid="5", trusted="4")]).settled
    assert event.outcome is Outcome.ESCALATED and event.final_hash == answer_hash("4") and event.paid_mid == 0


def test_mid_rejections() -> None:
    backend = market()
    domain = backend.domain
    reasons = {
        Reason.UNNEEDED_MID_ANSWER: build(domain, with_mid(), mid="4"),
        Reason.NO_MID_PROVIDER: build(domain, authorization(), a="4", b="5", mid="4"),
        Reason.PRICE_ABOVE_MAX: build(domain, with_mid(max_price_mid=4_999), a="4", b="5", mid="4"),
        Reason.PARTIES_NOT_DISTINCT: build(domain, with_mid(mid_provider=ADDRESS["trusted"]), a="4", b="5", trusted="4"),
        Reason.BAD_MID_SIGNATURE: Settlement(
            **{**build(domain, with_mid(), a="4", b="5", mid="4").__dict__, "price_mid": 4_999}
        ),
    }
    for reason, settlement in reasons.items():
        assert backend.submit([settlement]).rejected[0].reason is reason, reason
    backend.set_mid_provider(ADDRESS["mid"], False)
    good = build(domain, with_mid(), a="4", b="5", mid="4")
    assert backend.submit([good]).rejected[0].reason is Reason.MID_PROVIDER_NOT_ALLOWED
    # The two allowlists are separate: being a trusted provider does not make one a mid provider.
    backend.set_trusted_provider(ADDRESS["mid"])
    assert backend.submit([good]).rejected[0].reason is Reason.MID_PROVIDER_NOT_ALLOWED
    assert [int(r) for r in (
        Reason.UNNEEDED_MID_ANSWER, Reason.NO_MID_PROVIDER, Reason.MID_PROVIDER_NOT_ALLOWED, Reason.BAD_MID_SIGNATURE,
        Reason.MID_ANSWER_LATE, Reason.MID_ANSWER_POSTED,
    )] == [20, 21, 22, 23, 24, 25]  # fmt: skip


def test_a_mid_answer_on_record_must_be_carried_and_counts_after_the_window_only_if_posted() -> None:
    clock = Clock()
    backend = market(clock)
    auth = with_mid()  # reveal deadline 1300, window 300: T = 1600
    decided = build(backend.domain, auth, a="4", b="5", mid="4")
    without = build(backend.domain, auth, a="4", b="5", trusted="5")
    a, b = decided.commitments()
    post = (auth, 5_000, a, b, decided.mid_hash, decided.mid_sig)

    clock.now = 1_600  # at T, not posted: the mid answer is late
    assert backend.submit([decided]).rejected[0].reason is Reason.MID_ANSWER_LATE
    with pytest.raises(SettlementError, match="TrustedWindowPassed"):
        backend.post_mid_answer(*post)

    clock.now = 1_500
    with pytest.raises(SettlementError, match="InvalidEvidence"):  # not the mid provider's signature
        backend.post_mid_answer(auth, 5_000, a, b, decided.mid_hash, decided.sig_a)
    with pytest.raises(SettlementError, match="InvalidEvidence"):  # a job without a mid provider
        backend.post_mid_answer(authorization(), 5_000, a, b, decided.mid_hash, decided.mid_sig)
    backend.post_mid_answer(*post)
    on_record = backend.posted_evidence(auth.job_key())
    assert on_record.mid_answer == mid_hash(auth.job_key(), 5_000, a, b, decided.mid_hash)
    assert on_record.trusted_answer == bytes(32)
    # Nobody can settle around it: a settlement that leaves the mid answer out is refused, before and after T.
    assert backend.submit([without]).rejected[0].reason is Reason.MID_ANSWER_POSTED
    other_mid = build(backend.domain, auth, a="4", b="5", mid="5")
    assert backend.submit([other_mid]).rejected[0].reason is Reason.MID_ANSWER_POSTED
    clock.now = 1_700
    assert backend.submit([build(backend.domain, auth, a="4", b="5")]).rejected[0].reason is Reason.MID_ANSWER_POSTED
    (event,) = backend.submit([decided]).settled
    assert event.outcome is Outcome.MID_DECIDED and event.paid_mid == 4_950


def test_caller_refuses_a_mid_provider_that_is_a_party_or_priced_without_a_name() -> None:
    account = CallerAccount(KEYS["caller"], Domain(31337, bytes.fromhex("22" * 20)))
    asked = {"prompt": "2+2", "task_class": "arith", "token": TOKEN, "budget": 30_000, "max_fee_bps": 200, "latest_expiry": 2_000}
    account.check(with_mid(), **asked)
    for change in ({"mid_provider": ADDRESS["a"]}, {"mid_provider": ADDRESS["trusted"]}, {"mid_provider": ADDRESS["caller"]}):
        with pytest.raises(CallerError):
            account.check(with_mid(**change), **asked)
    with pytest.raises(CallerError):
        account.check(authorization(max_price_mid=1), **asked)


def test_channel_pull_credits_only_what_is_new_and_checks_the_voucher() -> None:
    backend = market(credit=0)
    account = CallerAccount(KEYS["caller"], backend.domain)
    descriptor = backend.open_channel(ADDRESS["caller"], TOKEN, 10_000)
    assert backend.pull(descriptor, 4_000, account.sign_voucher(descriptor, 4_000)) == 4_000
    assert backend.pull(descriptor, 6_000, account.sign_voucher(descriptor, 6_000)) == 2_000
    assert backend.pull(descriptor, 5_000, account.sign_voucher(descriptor, 5_000)) == 0
    assert backend.credit_of(TOKEN, ADDRESS["caller"]) == 6_000
    with pytest.raises(SettlementError):
        backend.pull(descriptor, 7_000, account.sign_voucher(descriptor, 6_999))
    with pytest.raises(SettlementError):
        backend.pull(descriptor, 10_001, account.sign_voucher(descriptor, 10_001))
    with pytest.raises(CallerError):
        CallerAccount(KEYS["other"], backend.domain).sign_voucher(descriptor, 1)


def test_lock_blocks_withdrawal_until_it_ends() -> None:
    clock = Clock()
    backend = market(clock)
    backend.lock(ADDRESS["caller"], TOKEN, 2_000)
    assert backend.locked_until(TOKEN, ADDRESS["caller"]) == 2_000
    with pytest.raises(SettlementError):
        backend.withdraw(ADDRESS["caller"], TOKEN, 1)
    with pytest.raises(SettlementError):
        backend.lock(ADDRESS["caller"], TOKEN, 1_999)
    clock.now = 2_000
    backend.withdraw(ADDRESS["caller"], TOKEN, 1_000_000)
    assert backend.total_credit(TOKEN) == 0


# ---- the caller's checks ------------------------------------------------------------------


def test_caller_verifies_the_settlement_of_its_job() -> None:
    backend = market()
    auth = authorization()
    (event,) = backend.submit([build(backend.domain, auth)]).settled
    verify_settlement(auth, event, answer=" 4 ")
    with pytest.raises(CallerError):
        verify_settlement(auth, event, answer="5")
    with pytest.raises(CallerError):
        verify_settlement(authorization(nonce=9), event)
    overcharged = JobSettled(**{**event.__dict__, "fee": 30_000})
    with pytest.raises(CallerError):
        verify_settlement(auth, overcharged)

    log = encode_job_settled(event, backend.address)
    assert decode_job_settled(log) == event
    calls: list[tuple[str, Any]] = []

    def rpc(method: str, params: list[Any]) -> Any:
        calls.append((method, params))
        return [log | {"address": to_hex(ADDRESS["other"])}, log]

    assert find_settlement(rpc, backend.address, auth) == event
    assert calls[0][0] == "eth_getLogs" and calls[0][1][0]["address"] == to_hex(backend.address)


def test_caller_refuses_to_sign_what_it_did_not_ask_for() -> None:
    account = CallerAccount(KEYS["caller"], Domain(31337, bytes.fromhex("22" * 20)))
    asked = {"prompt": "2+2", "task_class": "arith", "token": TOKEN, "budget": 25_000, "max_fee_bps": 200, "latest_expiry": 2_000}
    account.check(authorization(), **asked)
    for change in ({"budget": 25_001}, {"spec_hash": keccak256(b"3+3")}, {"expiry": 2_001}, {"max_fee_bps": 201}, {"provider_b": ADDRESS["a"]}):
        with pytest.raises(CallerError):
            account.check(authorization(**change), **asked)
    with pytest.raises(CallerError):
        account.check(authorization(), **asked, used_nonces=[1])
    with pytest.raises(CallerError):
        account.sign(authorization(caller=ADDRESS["other"]))


# ---- the chain backend: simulate only ------------------------------------------------------


class Node:
    """A scripted JSON-RPC node holding a MemorySettlement: answers views and simulations from it."""

    def __init__(self, chain_id: int, backend: MemorySettlement) -> None:
        self.chain_id = chain_id
        self.backend = backend
        self.methods: list[str] = []

    def __call__(self, method: str, params: list[Any]) -> Any:
        self.methods.append(method)
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(self.backend.now())}
        if method == "eth_estimateGas":
            return hex(210_000)
        assert method == "eth_call", method
        data = bytes.fromhex(params[0]["data"][2:])
        head, body = data[:4], data[4:]
        if head == selector("feeBps()"):
            return to_hex(word(self.backend.fee_bps()))
        views = {
            selector("flatFee()"): self.backend.flat_fee, selector("maxCreditPerAccount()"): self.backend.max_credit_per_account,
            selector("maxTotalPerToken()"): self.backend.max_total_per_token,
        }  # fmt: skip
        if head in views:
            return to_hex(word(views[head]()))
        if head == selector("totalCredit(address)"):
            return to_hex(word(self.backend.total_credit(body[12:32])))
        if head == selector("creditOf(address,address)"):
            return to_hex(word(self.backend.credit_of(body[12:32], body[44:64])))
        if head == selector("isNonceUsed(address,uint256)"):
            return to_hex(word(int(self.backend.is_nonce_used(body[12:32], int.from_bytes(body[32:], "big")))))
        if head == POSTED_EVIDENCE:
            return to_hex(b"".join(self.backend.posted_evidence(body[:32])))
        if head in (selector("isMidProvider(address)"), selector("isTrustedProvider(address)")):
            listed = self.backend.is_mid_provider if head == selector("isMidProvider(address)") else self.backend.is_trusted_provider
            return to_hex(word(int(listed(body[12:32]))))
        if head in (POST_REVEAL, POST_TRUSTED_ANSWER, POST_MID_ANSWER):
            raw, *rest = decode(POST_REVEAL_TYPES if head == POST_REVEAL else POST_TRUSTED_TYPES, body)
            auth = _from_tuple((raw, *[0] * 17)).auth
            snapshot = self.backend._snapshot()
            try:
                if head == POST_REVEAL:
                    self.backend.post_reveal(bytes.fromhex(params[0]["from"][2:]), auth, *rest)
                elif head == POST_MID_ANSWER:
                    self.backend.post_mid_answer(auth, *rest)
                else:
                    self.backend.post_trusted_answer(auth, *rest)
            except SettlementError as error:
                raise RpcError(f"execution reverted: {error}") from None
            finally:
                self.backend._restore(snapshot)
            return "0x"
        if head == SETTLE:
            (raw,) = decode([SETTLEMENT_ABI_TYPE], body)
            jobs, strict = [raw], True
        else:
            assert head == PULL_AND_SETTLE  # the relayer's entry point; no vouchers in these tests
            pulls, jobs, strict = decode([f"{PULL_REQUEST_ABI_TYPE}[]", f"{SETTLEMENT_ABI_TYPE}[]", "bool"], body)
            assert pulls == ()
        # Simulate on a copy: an eth_call changes nothing.
        snapshot = self.backend._snapshot()
        try:
            self.backend.submit([_from_tuple(job) for job in jobs], strict=strict)
        except SettlementRejected as rejected:
            data = to_hex(REJECTED_SELECTOR + encode(["bytes32", "uint8"], [rejected.job_key, int(rejected.reason)]))
            raise RpcError("execution reverted", data) from None
        finally:
            self.backend._restore(snapshot)
        return "0x"


def _from_tuple(raw: Any) -> Settlement:
    auth = JobAuthorization(*raw[0])
    names = ("price_a", "answer_hash_a", "salt_a", "commitment_a", "price_b", "answer_hash_b", "salt_b",
             "commitment_b", "price_mid", "mid_hash", "price_trusted", "trusted_hash", "caller_sig", "sig_a", "sig_b",
             "mid_sig", "trusted_sig")  # fmt: skip
    values = dict(zip(names, raw[1:], strict=True))
    for name in ("caller", "token", "provider_a", "provider_b", "mid_provider", "trusted_provider"):
        auth = JobAuthorization(**{**auth.__dict__, name: bytes.fromhex(getattr(auth, name)[2:])})
    return Settlement(auth, **values)


@pytest.mark.parametrize("chain_id", [1, 4217, 8453])
def test_chain_backend_refuses_every_chain_but_a_local_node_and_tempo_testnet(chain_id: int) -> None:
    with pytest.raises(SettlementError, match="not allowed"):
        ChainSettlement(Node(chain_id, market()), bytes.fromhex("33" * 20))


@pytest.mark.parametrize("chain_id", [31337, 42431])
def test_chain_backend_simulates_and_returns_an_unsigned_transaction(chain_id: int) -> None:
    memory = market()
    node = Node(chain_id, memory)
    chain = ChainSettlement(node, memory.address)
    assert chain.fee_bps() == 200 and chain.credit_of(TOKEN, ADDRESS["caller"]) == 1_000_000
    good = build(memory.domain, authorization())
    bad = build(memory.domain, authorization(nonce=2, budget=10))
    result = chain.submit([good, bad])
    assert not result.final and result.transaction is not None
    assert [r.reason for r in result.rejected] == [Reason.OVER_BUDGET]
    assert result.settled == (expected_event(good, 200),)
    transaction = result.transaction.to_json()
    assert transaction["chainId"] == chain_id and transaction["to"] == to_hex(memory.address)
    assert transaction["data"].startswith(to_hex(PULL_AND_SETTLE)) and int(transaction["gas"], 16) == 210_000
    types = [f"{PULL_REQUEST_ABI_TYPE}[]", f"{SETTLEMENT_ABI_TYPE}[]", "bool"]
    pulls, jobs, strict = decode(types, bytes.fromhex(transaction["data"][10:]))
    assert pulls == () and len(jobs) == 1 and strict is False
    # Nothing happened: the node's state is untouched and no sending method was ever called.
    assert memory.credit_of(TOKEN, ADDRESS["caller"]) == 1_000_000 and not memory.is_nonce_used(ADDRESS["caller"], 1)
    assert set(node.methods) <= {"eth_chainId", "eth_call", "eth_estimateGas", "eth_getBlockByNumber"}
    assert not any(part in name for name in dir(chain) for part in ("send_", "sign", "broadcast", "raw_transaction"))
    with pytest.raises(SettlementRejected):
        chain.submit([bad], strict=True)


def test_chain_backend_reports_a_batch_that_only_fails_together() -> None:
    memory = market(credit=3_000)
    chain = ChainSettlement(Node(31337, memory), memory.address)
    jobs = [build(memory.domain, authorization()), build(memory.domain, authorization(nonce=2))]
    with pytest.raises(SettlementError, match="fails together"):
        chain.submit(jobs)


def test_chain_backend_builds_evidence_posts_unsigned_and_reads_what_is_on_record() -> None:
    clock = Clock()
    memory = market(clock)
    node = Node(42431, memory)
    chain = ChainSettlement(node, memory.address)
    auth = authorization()
    full = build(memory.domain, auth, a="4", b="5", trusted="5")
    commitment_a, commit_a = signed_commit(memory, auth, "a", "4")
    commitment_b, commit_b = signed_commit(memory, auth, "b", "5")
    assert chain.posted_evidence(auth.job_key()) == (bytes(32), bytes(32), bytes(32), bytes(32))
    assert chain.is_trusted_provider(ADDRESS["trusted"]) and not chain.is_trusted_provider(ADDRESS["mid"])
    assert chain.is_mid_provider(ADDRESS["mid"]) and not chain.is_mid_provider(ADDRESS["trusted"])

    posted = chain.post_trusted_answer(auth, 20_000, commitment_a, commitment_b, full.trusted_hash, full.trusted_sig)
    assert posted.chain_id == 42431 and posted.to == to_hex(memory.address) and posted.gas == 210_000
    data = bytes.fromhex(posted.data[2:])
    assert data == post_trusted_answer_calldata(auth, 20_000, commitment_a, commitment_b, full.trusted_hash, full.trusted_sig)
    assert data[:4] == POST_TRUSTED_ANSWER
    with pytest.raises(SettlementError, match="would revert"):  # not the trusted provider's signature
        chain.post_trusted_answer(auth, 20_000, commitment_a, commitment_b, full.trusted_hash, full.sig_a)

    reveal = post_reveal_calldata(auth, 1_000, full.answer_hash_a, full.salt_a, 1_000, commitment_b, full.sig_a, commit_a, commit_b)
    assert reveal[:4] == POST_REVEAL
    assert chain.unsent(reveal, ADDRESS["a"]).data == to_hex(reveal)
    with pytest.raises(SettlementError, match="would revert"):  # only the revealing provider may post its reveal
        chain.unsent(reveal, ADDRESS["b"])
    clock.now = 1_300
    with pytest.raises(SettlementError, match="would revert"):  # the reveal deadline has passed
        chain.unsent(reveal, ADDRESS["a"])

    # Simulations left nothing behind; once the calls are really made the chain view shows them.
    assert memory.posted_evidence(auth.job_key()) == (bytes(32), bytes(32), bytes(32), bytes(32))
    clock.now = 1_000
    memory.post_reveal(ADDRESS["a"], auth, 1_000, full.answer_hash_a, full.salt_a, 1_000, commitment_b, full.sig_a, commit_a, commit_b)
    memory.post_trusted_answer(auth, 20_000, commitment_a, commitment_b, full.trusted_hash, full.trusted_sig)
    on_record = chain.posted_evidence(auth.job_key())
    assert on_record.commitment_a == commitment_a and on_record.commitment_b == bytes(32)
    assert on_record.mid_answer == bytes(32) and on_record.trusted_answer != bytes(32)

    # The mid answer of a job with a middle rung: built unsigned the same way, read back in its own field.
    laddered = with_mid(nonce=2)
    carried = build(memory.domain, laddered, a="4", b="5", mid="4")
    a2, b2 = carried.commitments()
    mid_post = chain.post_mid_answer(laddered, 5_000, a2, b2, carried.mid_hash, carried.mid_sig)
    data = bytes.fromhex(mid_post.data[2:])
    assert data[:4] == POST_MID_ANSWER != POST_TRUSTED_ANSWER
    assert data == post_mid_answer_calldata(laddered, 5_000, a2, b2, carried.mid_hash, carried.mid_sig)
    with pytest.raises(SettlementError, match="would revert"):  # a job without a mid provider takes no mid answer
        chain.post_mid_answer(auth, 5_000, commitment_a, commitment_b, carried.mid_hash, carried.mid_sig)
    memory.post_mid_answer(laddered, 5_000, a2, b2, carried.mid_hash, carried.mid_sig)
    on_record = chain.posted_evidence(laddered.job_key())
    assert on_record.mid_answer == mid_hash(laddered.job_key(), 5_000, a2, b2, carried.mid_hash)
    assert on_record.trusted_answer == bytes(32)
    assert set(node.methods) <= {"eth_chainId", "eth_call", "eth_estimateGas", "eth_getBlockByNumber"}


# ---- the settlement contract's own test vectors ------------------------------------------------------


def test_messages_match_the_contracts_published_vectors() -> None:
    """`contracts/vectors.json` is checked against the contract by its own test suite; this checks this
    package against the same file, so both sides sign and hash the same bytes. Four jobs: decided by the
    mid provider, escalated past it, a job without a mid provider, and an agreed job that pays the flat fee."""
    import json
    from pathlib import Path

    from vw_client.caller import pack_result, unpack_result
    from vw_client.settlement import (
        DOMAIN_VERSION,
        JOB_AUTHORIZATION_TYPEHASH,
        MID_ANSWER_TYPEHASH,
        PROVIDER_COMMIT_TYPEHASH,
        PROVIDER_REVEAL_TYPEHASH,
        TRUSTED_ANSWER_TYPEHASH,
        from_hex,
    )

    path = Path(__file__).resolve().parents[2] / "contracts" / "vectors.json"
    if not path.exists():
        pytest.skip("contracts/vectors.json is not present")
    v = json.loads(path.read_text())
    domain = Domain(v["chainId"], from_hex(v["verifyingContract"], 20))
    assert v["domain"]["version"] == DOMAIN_VERSION == "3"
    assert domain.separator() == from_hex(v["domainSeparator"], 32)
    ours_hashes = {
        "JobAuthorization": JOB_AUTHORIZATION_TYPEHASH, "ProviderCommit": PROVIDER_COMMIT_TYPEHASH,
        "ProviderReveal": PROVIDER_REVEAL_TYPEHASH, "MidAnswer": MID_ANSWER_TYPEHASH, "TrustedAnswer": TRUSTED_ANSWER_TYPEHASH,
    }  # fmt: skip
    assert {name: to_hex(value) for name, value in ours_hashes.items()} == {k: h.lower() for k, h in v["typeHashes"].items()}
    assert set(v["jobs"]) == {"midDecided", "escalatedPastMid", "noMidProvider", "agreedWithFlatFee"}
    snake = {"providerA": "provider_a", "providerB": "provider_b", "midProvider": "mid_provider",
             "trustedProvider": "trusted_provider", "taskClass": "task_class", "specHash": "spec_hash",
             "maxPriceA": "max_price_a", "maxPriceB": "max_price_b", "maxPriceMid": "max_price_mid",
             "maxPriceTrusted": "max_price_trusted", "maxFeeBps": "max_fee_bps", "maxFlatFee": "max_flat_fee", "revealDeadline": "reveal_deadline"}  # fmt: skip
    a, b, mid, trusted = (from_hex(v["accounts"][name], 20) for name in ("providerA", "providerB", "mid", "trusted"))
    backend = MemorySettlement(
        chain_id=v["chainId"], address=from_hex(v["verifyingContract"], 20), treasury=b"\xfe" * 20, fee_bps=v["feeBps"],
        clock=lambda: 2_000_000_000 - 10,
    )
    backend.set_trusted_provider(trusted)
    backend.set_mid_provider(mid)
    outcomes = {}
    for name, job in v["jobs"].items():
        message = job["authorization"]["typedData"]["message"]
        auth = JobAuthorization.from_json({snake.get(key, key): value for key, value in message.items()})
        job_key = auth.job_key()
        assert job_key == from_hex(job["jobKey"], 32), name
        assert domain.digest(job_key) == from_hex(job["authorization"]["digest"], 32), name
        ours, theirs = authorization_typed_data(domain, auth), job["authorization"]["typedData"]
        assert ours["primaryType"] == theirs["primaryType"], name
        assert ours["types"]["JobAuthorization"] == theirs["types"]["JobAuthorization"], name
        assert ours["domain"] == theirs["domain"] | {"verifyingContract": theirs["domain"]["verifyingContract"].lower()}
        assert auth.has_mid == (name != "noMidProvider")
        hash_a, hash_b = from_hex(job["answerHashA"], 32), from_hex(job["answerHashB"], 32)
        salt_a, salt_b = from_hex(job["saltA"], 32), from_hex(job["saltB"], 32)
        commitment_a, commitment_b = commitment_of(job_key, a, hash_a, salt_a), commitment_of(job_key, b, hash_b, salt_b)
        assert (commitment_a, commitment_b) == (from_hex(job["commitmentA"], 32), from_hex(job["commitmentB"], 32)), name
        digests = {
            "commitA": commit_hash(job_key, a, job["priceA"], commitment_a),
            "commitB": commit_hash(job_key, b, job["priceB"], commitment_b),
            "revealA": reveal_hash(job_key, a, job["priceA"], hash_a, salt_a, commitment_b),
            "revealB": reveal_hash(job_key, b, job["priceB"], hash_b, salt_b, commitment_a),
        }
        fields: dict[str, Any] = {}
        if job["hasMidAnswer"]:
            final_mid = from_hex(job["answerHashMid"], 32)
            digests["midAnswer"] = mid_hash(job_key, job["priceMid"], commitment_a, commitment_b, final_mid)
            fields |= {"price_mid": job["priceMid"], "mid_hash": final_mid, "mid_sig": from_hex(job["midAnswer"]["signature"])}
            assert from_hex(job["midAnswer"]["signer"], 20) == mid
        if job["hasTrustedAnswer"]:
            final = from_hex(job["answerHashTrusted"], 32)
            digests["trustedAnswer"] = trusted_hash(job_key, job["priceTrusted"], commitment_a, commitment_b, final)
            fields |= {
                "price_trusted": job["priceTrusted"], "trusted_hash": final,
                "trusted_sig": from_hex(job["trustedAnswer"]["signature"]),
            }  # fmt: skip
        assert job["hasMidAnswer"] == ("midAnswer" in job) and job["hasTrustedAnswer"] == ("trustedAnswer" in job)
        for part, struct_hash in digests.items():
            assert domain.digest(struct_hash) == from_hex(job[part]["digest"], 32), (name, part)
        for part in ("authorization", *digests):
            signer = from_hex(job[part]["signer"], 20)
            assert valid_signature(signer, from_hex(job[part]["digest"], 32), from_hex(job[part]["signature"])), (name, part)

        # The same job through the in-memory mirror gives the contract's expected result.
        backend.set_token_allowed(auth.token)
        backend.deposit(auth.caller, auth.token, 1_000_000)
        settlement = Settlement(
            auth, price_a=job["priceA"], answer_hash_a=hash_a, salt_a=salt_a, price_b=job["priceB"], answer_hash_b=hash_b,
            salt_b=salt_b, caller_sig=from_hex(job["authorization"]["signature"]),
            sig_a=from_hex(job["revealA"]["signature"]), sig_b=from_hex(job["revealB"]["signature"]), **fields,
        )  # fmt: skip
        flat_fee = job.get("contractFlatFee", 0)
        backend.set_flat_fee(flat_fee)
        assert expected_event(settlement, v["feeBps"], flat_fee) == backend.submit([settlement]).settled[0]
        event = backend.settled_event(job_key)
        assert event is not None
        expected = job["expected"]
        assert (int(event.outcome), event.flags) == (expected["outcome"], expected["flags"]), name
        assert (event.paid_a, event.paid_b, event.paid_mid, event.paid_trusted, event.fee, event.charged) == (
            expected["paidA"], expected["paidB"], expected["paidMid"], expected["paidTrusted"], expected["fee"],
            expected["callerCharged"],
        ), name  # fmt: skip
        assert event.flat_fee == expected.get("flatFee", 0) == (flat_fee if name == "agreedWithFlatFee" else event.flat_fee)
        assert unpack_result(pack_result(event)) == (
            event.outcome, event.flags, expected["paidA"], expected["paidB"], expected["paidTrusted"], expected["fee"]
        )  # fmt: skip
        assert decode_job_settled(encode_job_settled(event, backend.address)) == event
        verify_settlement(auth, event)
        outcomes[name] = (event.outcome, event.decided_by)
    assert outcomes == {
        "midDecided": (Outcome.MID_DECIDED, "mid"),
        "escalatedPastMid": (Outcome.ESCALATED, "trusted"),
        "noMidProvider": (Outcome.ESCALATED, "trusted"),
        "agreedWithFlatFee": (Outcome.AGREED, "low_cost"),
    }
    assert backend.settled_event(from_hex(v["jobs"]["agreedWithFlatFee"]["jobKey"], 32)).flat_fee == 2_500  # type: ignore[union-attr]
