"""The settlement message formats and the two settlement backends.

The in-memory backend is checked rule by rule against what WorkSettlement.sol does; the chain
backend is checked against a scripted JSON-RPC node: it may only read, simulate and return unsigned
transactions.
"""

from __future__ import annotations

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
    Outcome,
    Reason,
    Settlement,
    Signer,
    authorization_typed_data,
    commit_hash,
    commitment_of,
    expected_event,
    reveal_hash,
    to_hex,
    trusted_hash,
    valid_signature,
    word,
)
from vw_client.settlement_backend import (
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
    RpcError,
    SettlementError,
    SettlementRejected,
    post_reveal_calldata,
    post_trusted_answer_calldata,
    selector,
    voucher_digest,
)

TOKEN = bytes.fromhex("20c0000000000000000000006a37da5c996874be")
KEYS = {name: Signer(keccak256(f"test-{name}".encode())) for name in ("caller", "a", "b", "trusted", "treasury", "other")}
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
    if credit:
        backend.deposit(ADDRESS["caller"], TOKEN, credit)
    return backend


def authorization(**changes: Any) -> JobAuthorization:
    values: dict[str, Any] = {
        "caller": ADDRESS["caller"], "nonce": 1, "token": TOKEN, "provider_a": ADDRESS["a"],
        "provider_b": ADDRESS["b"], "trusted_provider": ADDRESS["trusted"], "task_class": task_class_id("arith"),
        "spec_hash": keccak256(b"2+2"), "max_price_a": 1_000, "max_price_b": 1_000, "max_price_trusted": 20_000,
        "max_fee_bps": 200, "budget": 25_000, "reveal_deadline": 1_300, "expiry": 2_000,
    }  # fmt: skip
    values.update(changes)
    return JobAuthorization(**values)


def build(
    domain: Domain,
    auth: JobAuthorization,
    *,
    a: str | None = "4",
    b: str | None = "4",
    trusted: str | None = None,
    price: int = 1_000,
    trusted_price: int = 20_000,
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
    assert backend.posted_evidence(job_key) == (commitment_a, bytes(32), bytes(32))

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
    assert backend.posted_evidence(job_key) == (bytes(32), bytes(32), bytes(32))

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
    assert backend.posted_evidence(auth.job_key())[2] == trusted_hash(auth.job_key(), 20_000, commitment_a, commitment_b, answered.trusted_hash)
    clock.now = 1_700
    assert backend.submit([unresolved]).rejected[0].reason is Reason.TRUSTED_ANSWER_POSTED
    another = build(backend.domain, auth, a="4", b="5", trusted="4")  # a second answer the provider signed: not the posted one
    assert backend.submit([another]).rejected[0].reason is Reason.TRUSTED_ANSWER_LATE
    (event,) = backend.submit([answered]).settled
    assert event.outcome is Outcome.ESCALATED and event.paid_trusted == 19_800
    with pytest.raises(SettlementRejected):
        backend.post_trusted_answer(*post) if clock.now < 1_600 else backend.settle(answered)
    assert [int(Reason.TRUSTED_ANSWER_LATE), int(Reason.TRUSTED_ANSWER_POSTED)] == [18, 19]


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
        if head == selector("creditOf(address,address)"):
            return to_hex(word(self.backend.credit_of(body[12:32], body[44:64])))
        if head == selector("isNonceUsed(address,uint256)"):
            return to_hex(word(int(self.backend.is_nonce_used(body[12:32], int.from_bytes(body[32:], "big")))))
        if head == POSTED_EVIDENCE:
            return to_hex(b"".join(self.backend.posted_evidence(body[:32])))
        if head in (POST_REVEAL, POST_TRUSTED_ANSWER):
            raw, *rest = decode(POST_REVEAL_TYPES if head == POST_REVEAL else POST_TRUSTED_TYPES, body)
            auth = _from_tuple((raw, *[0] * 14)).auth
            snapshot = self.backend._snapshot()
            try:
                if head == POST_REVEAL:
                    self.backend.post_reveal(bytes.fromhex(params[0]["from"][2:]), auth, *rest)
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
             "commitment_b", "price_trusted", "trusted_hash", "caller_sig", "sig_a", "sig_b", "trusted_sig")  # fmt: skip
    values = dict(zip(names, raw[1:], strict=True))
    for name in ("caller", "token", "provider_a", "provider_b", "trusted_provider"):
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
    assert chain.posted_evidence(auth.job_key()) == (bytes(32), bytes(32), bytes(32))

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
    assert memory.posted_evidence(auth.job_key()) == (bytes(32), bytes(32), bytes(32))
    clock.now = 1_000
    memory.post_reveal(ADDRESS["a"], auth, 1_000, full.answer_hash_a, full.salt_a, 1_000, commitment_b, full.sig_a, commit_a, commit_b)
    memory.post_trusted_answer(auth, 20_000, commitment_a, commitment_b, full.trusted_hash, full.trusted_sig)
    on_record = chain.posted_evidence(auth.job_key())
    assert on_record[0] == commitment_a and on_record[1] == bytes(32) and on_record[2] != bytes(32)
    assert set(node.methods) <= {"eth_chainId", "eth_call", "eth_estimateGas", "eth_getBlockByNumber"}


# ---- the settlement contract's own test vectors ------------------------------------------------------


def test_messages_match_the_contracts_published_vectors() -> None:
    """`settlement/vectors.json` is checked against the contract by its own test suite; this checks this
    package against the same file, so both sides sign and hash the same bytes."""
    import json
    from pathlib import Path

    from vw_client.caller import pack_result, unpack_result
    from vw_client.settlement import from_hex
    from vw_client.settlement_backend import ZERO32

    path = Path(__file__).resolve().parents[2] / "settlement" / "vectors.json"
    if not path.exists():
        pytest.skip("settlement/vectors.json is not present")
    v = json.loads(path.read_text())
    domain = Domain(v["chainId"], from_hex(v["verifyingContract"], 20))
    assert domain.separator() == from_hex(v["domainSeparator"], 32)
    message = v["authorization"]["typedData"]["message"]
    snake = {"providerA": "provider_a", "providerB": "provider_b", "trustedProvider": "trusted_provider",
             "taskClass": "task_class", "specHash": "spec_hash", "maxPriceA": "max_price_a", "maxPriceB": "max_price_b",
             "maxPriceTrusted": "max_price_trusted", "maxFeeBps": "max_fee_bps", "revealDeadline": "reveal_deadline"}  # fmt: skip
    auth = JobAuthorization.from_json({snake.get(key, key): value for key, value in message.items()})
    job_key = auth.job_key()
    assert job_key == from_hex(v["jobKey"], 32)
    assert domain.digest(job_key) == from_hex(v["authorization"]["digest"], 32)
    ours, theirs = authorization_typed_data(domain, auth), v["authorization"]["typedData"]
    assert ours["primaryType"] == theirs["primaryType"] and ours["types"]["JobAuthorization"] == theirs["types"]["JobAuthorization"]
    a, b, trusted = (from_hex(v["accounts"][name], 20) for name in ("providerA", "providerB", "trusted"))
    hash_a, hash_b, final = (from_hex(v[name], 32) for name in ("answerHashA", "answerHashB", "answerHashTrusted"))
    salt_a, salt_b = from_hex(v["saltA"], 32), from_hex(v["saltB"], 32)
    commitment_a, commitment_b = commitment_of(job_key, a, hash_a, salt_a), commitment_of(job_key, b, hash_b, salt_b)
    assert (commitment_a, commitment_b) == (from_hex(v["commitmentA"], 32), from_hex(v["commitmentB"], 32))
    digests = {
        "commitA": commit_hash(job_key, a, v["priceA"], commitment_a),
        "commitB": commit_hash(job_key, b, v["priceB"], commitment_b),
        "revealA": reveal_hash(job_key, a, v["priceA"], hash_a, salt_a, commitment_b),
        "revealB": reveal_hash(job_key, b, v["priceB"], hash_b, salt_b, commitment_a),
        "trustedAnswer": trusted_hash(job_key, v["priceTrusted"], commitment_a, commitment_b, final),
    }
    for name, struct_hash in digests.items():
        assert domain.digest(struct_hash) == from_hex(v[name]["digest"], 32), name
    for name in ("authorization", *digests):
        signer = from_hex(v[name]["signer"], 20)
        assert valid_signature(signer, from_hex(v[name]["digest"], 32), from_hex(v[name]["signature"])), name

    # The same job through the in-memory mirror gives the contract's expected result.
    backend = MemorySettlement(
        chain_id=v["chainId"], address=from_hex(v["verifyingContract"], 20), treasury=b"\xfe" * 20, fee_bps=200,
        clock=lambda: 2_000_000_000 - 10,
    )
    backend.set_trusted_provider(trusted)
    backend.set_token_allowed(auth.token)
    backend.deposit(auth.caller, auth.token, 1_000_000)
    settlement = Settlement(
        auth, v["priceA"], hash_a, salt_a, ZERO32, v["priceB"], hash_b, salt_b, ZERO32, v["priceTrusted"], final,
        from_hex(v["authorization"]["signature"]), from_hex(v["revealA"]["signature"]),
        from_hex(v["revealB"]["signature"]), from_hex(v["trustedAnswer"]["signature"]),
    )  # fmt: skip
    (event,) = backend.submit([settlement]).settled
    expected = v["expected"]
    assert event.outcome.name.lower() == expected["outcome"].lower() and event.flags == expected["flags"]
    assert (event.paid_a, event.paid_b, event.paid_trusted, event.fee, event.charged) == (
        expected["paidA"], expected["paidB"], expected["paidTrusted"], expected["fee"], expected["callerCharged"],
    )  # fmt: skip
    assert unpack_result(pack_result(event)) == (event.outcome, event.flags, 9900, 0, 99000, 2200)
