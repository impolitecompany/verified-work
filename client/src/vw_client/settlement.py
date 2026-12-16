"""The WorkSettlement contract's message formats, and nothing else.

Everything that depends on the exact EIP-712 types, field order, commitment preimage, fee split or
event layout of `settlement/src/WorkSettlement.sol` lives in this module, so a change to the
contract is a change here. It was written against the contract source as it stood on 2026-12-15
(domain name "WorkSettlement", version "2": the ladder with a mid provider inside one job); `ASSUMPTIONS` lists what was taken from it.

Addresses and hashes are raw bytes. Amounts are integers in the token's base units.
Signing needs the `eth-account` package (extra `market`); hashing does not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from enum import IntEnum
from typing import Any

from .canonical import keccak256
from .model import Address

ASSUMPTIONS = (
    "EIP-712 domain: name 'WorkSettlement', version '3', chainId, verifyingContract = the proxy address.",
    "jobKey is the struct hash of JobAuthorization (eighteen static words after the type hash), not the digest.",
    "commitment = keccak256(abi.encodePacked(jobKey, provider, answerHash, salt)): 32 + 20 + 32 + 32 bytes.",
    (
        "A provider that revealed is checked by its ProviderReveal signature only; one that did not, by its "
        "ProviderCommit signature. Both commitments must be non-zero, so a job in which one provider never "
        "committed cannot be settled at all."
    ),
    (
        "One job carries the whole ladder: two low-cost providers, optionally a mid provider (zero address and "
        "zero maxPriceMid: none), and a trusted provider. The highest rung present decides: both reveals equal -> "
        "Agreed (no mid or trusted answer may be carried); else a trusted answer -> Escalated; else a mid answer "
        "equal to a revealed answer -> MidDecided; else, from T on, Unresolved."
    ),
    (
        "MidAnswer and TrustedAnswer(jobKey, price, commitmentA, commitmentB, answerHash) have the same fields "
        "under different type hashes and do not name the signer; the signer must be auth.midProvider / "
        "auth.trustedProvider and on the contract's mid / trusted allowlist (two separate lists, read only when "
        "an answer is used). Each signs the two commitments used in the settlement, so a mid or trusted provider "
        "must hold both signed ProviderCommit messages before it answers. The trusted answer does not sign the "
        "mid answer."
    ),
    (
        "Fee: half = price * feeBps / 20000 (floor). A payee receives price - half, the caller is charged "
        "price + half, the treasury receives 2 * half. Paid: the provider that decided, and every other of A, B "
        "and mid whose carried answer equals the final hash. The sum of the charges must not exceed budget."
    ),
    (
        "Signatures are 65 bytes r || s || v with v in {27, 28} and low s (64-byte EIP-2098 also accepted). "
        "Contract signers (EIP-1271) and Tempo's signature precompile are not modelled here."
    ),
    (
        "Nonces are a bitmap per caller, one storage word per 256 consecutive nonces (word index nonce >> 8): any "
        "unused uint256 works, consumed only by a successful settlement; consecutive nonces share a word."
    ),
    (
        "Time and evidence: T = revealDeadline + trustedWindow, one window for the mid and the trusted answer. In "
        "every settlement that is not Agreed, for each of the two: the answer carried and the answer on record "
        "(postMidAnswer / postTrustedAnswer, before T) must be the same, except that before T an answer may be "
        "carried while none is on record (else MidAnswerPosted / TrustedAnswerPosted when another is on record, "
        "MidAnswerLate / TrustedAnswerLate when none is and T has passed). Unresolved settles only from T on. "
        "postReveal (before revealDeadline, by the provider itself, with its own ProviderCommit signature and the "
        "counterparty's) records the commitment the reveal opens; a settlement that claims that provider did not "
        "reveal that same commitment is rejected (EvidenceContradicts). Evidence is not cleared by settlement."
    ),
    (
        "JobSettled flags: bit 0 A revealed, bit 1 B revealed, bit 2 A matched the final hash, bit 3 B matched, "
        "bit 4 a mid answer was carried, bit 5 the mid answer equals the final hash."
    ),
    (
        "JobSettled(bytes32 indexed jobKey, address indexed caller, address token, address providerA, address "
        "providerB, address midProvider, address trustedProvider, bytes32 taskClass, bytes32 specHash, bytes32 "
        "finalHash, uint256 result, uint256 paidMid, uint256 flatFee) with result = outcome | flags << 8 | "
        "paidA << 16 | paidB << 76 | paidTrusted << 136 | fee << 196; a price is at most 2^56 - 1."
    ),
    (
        "Flat fee: the contract's flatFee() (owner-set, at most 10,000 units) is charged to the caller once and "
        "credited to the treasury on every outcome but Unresolved; it counts toward the budget and is part of the "
        "event's `fee`. A job whose maxFlatFee is below it is rejected (FlatFeeAboveMax), before the outcome."
    ),
    (
        "Deposit caps (setCaps): an inflow (pull, deposit) that would take an account's credit above "
        "maxCreditPerAccount or a token's total credit above maxTotalPerToken reverts; zero means no cap. In a "
        "non-strict pullAndSettleBatch a refused pull is skipped (PullRejected) and the rest goes on."
    ),
    "The token allowlist is read only when money comes in (pull, deposit).",
)

DOMAIN_NAME = "WorkSettlement"
DOMAIN_VERSION = "3"
MAX_FLAT_FEE = 10_000  # token units: the most the owner can set as the flat per-job fee
MAX_FEE_BPS = 2000
MAX_PRICE = 2**56 - 1  # type(uint56).max: what fits the packed JobSettled result word
MIN_TRUSTED_WINDOW = 5 * 60
MAX_TRUSTED_WINDOW = 7 * 24 * 3600
MAX_LOCK = 30 * 24 * 3600
ZERO32 = bytes(32)
ZERO_ADDRESS = bytes(20)
_HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0

JOB_AUTHORIZATION_TYPE = (
    "JobAuthorization(address caller,uint256 nonce,address token,address providerA,address providerB,"
    "address midProvider,address trustedProvider,bytes32 taskClass,bytes32 specHash,uint256 maxPriceA,"
    "uint256 maxPriceB,uint256 maxPriceMid,uint256 maxPriceTrusted,uint256 maxFeeBps,uint256 maxFlatFee,uint256 budget,"
    "uint256 revealDeadline,uint256 expiry)"
)
PROVIDER_COMMIT_TYPE = "ProviderCommit(bytes32 jobKey,address provider,uint256 price,bytes32 commitment)"
PROVIDER_REVEAL_TYPE = (
    "ProviderReveal(bytes32 jobKey,address provider,uint256 price,bytes32 answerHash,bytes32 salt,"
    "bytes32 counterpartyCommitment)"
)
MID_ANSWER_TYPE = "MidAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
TRUSTED_ANSWER_TYPE = (
    "TrustedAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
)
DOMAIN_TYPE = "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"

JOB_AUTHORIZATION_TYPEHASH = keccak256(JOB_AUTHORIZATION_TYPE.encode())
PROVIDER_COMMIT_TYPEHASH = keccak256(PROVIDER_COMMIT_TYPE.encode())
PROVIDER_REVEAL_TYPEHASH = keccak256(PROVIDER_REVEAL_TYPE.encode())
MID_ANSWER_TYPEHASH = keccak256(MID_ANSWER_TYPE.encode())
TRUSTED_ANSWER_TYPEHASH = keccak256(TRUSTED_ANSWER_TYPE.encode())
DOMAIN_TYPEHASH = keccak256(DOMAIN_TYPE.encode())


class Outcome(IntEnum):
    AGREED = 0
    ESCALATED = 1
    UNRESOLVED = 2
    MID_DECIDED = 3


class Reason(IntEnum):
    """Why a job was not settled, in the contract's order."""

    NONE = 0
    EXPIRED = 1
    PARTIES_NOT_DISTINCT = 2
    FEE_ABOVE_MAX = 3
    UNNEEDED_TRUSTED_ANSWER = 4
    REVEAL_DEADLINE_NOT_REACHED = 5
    TRUSTED_WINDOW_NOT_OVER = 6
    PRICE_ABOVE_MAX = 7
    BAD_CALLER_SIGNATURE = 8
    ZERO_COMMITMENT = 9
    BAD_SIGNATURE_A = 10
    BAD_SIGNATURE_B = 11
    TRUSTED_PROVIDER_NOT_ALLOWED = 12
    BAD_TRUSTED_SIGNATURE = 13
    OVER_BUDGET = 14
    NONCE_USED = 15
    INSUFFICIENT_CREDIT = 16
    EVIDENCE_CONTRADICTS = 17
    TRUSTED_ANSWER_LATE = 18
    TRUSTED_ANSWER_POSTED = 19
    UNNEEDED_MID_ANSWER = 20
    NO_MID_PROVIDER = 21
    MID_PROVIDER_NOT_ALLOWED = 22
    BAD_MID_SIGNATURE = 23
    MID_ANSWER_LATE = 24
    MID_ANSWER_POSTED = 25
    FLAT_FEE_ABOVE_MAX = 26


FLAG_REVEALED_A, FLAG_REVEALED_B, FLAG_MATCHED_A, FLAG_MATCHED_B = 1, 2, 4, 8
FLAG_MID_ANSWERED, FLAG_MID_MATCHED = 16, 32


# ---- words -----------------------------------------------------------------------------------


def word(value: int | bytes) -> bytes:
    """One ABI word: an unsigned integer, a 20-byte address (left-padded) or a 32-byte value."""
    if isinstance(value, int):
        if not 0 <= value < 2**256:
            raise ValueError("integer does not fit a uint256")
        return value.to_bytes(32, "big")
    if len(value) == 20:
        return bytes(12) + value
    if len(value) == 32:
        return value
    raise ValueError("expected an integer, a 20-byte address or a 32-byte value")


def to_hex(value: bytes) -> str:
    return "0x" + value.hex()


def from_hex(text: str, length: int | None = None) -> bytes:
    if not isinstance(text, str) or not text.startswith("0x"):
        raise ValueError("expected a 0x-prefixed hex string")
    data = bytes.fromhex(text[2:])
    if length is not None and len(data) != length:
        raise ValueError(f"expected {length} bytes, got {len(data)}")
    return data


@dataclass(frozen=True)
class Domain:
    chain_id: int
    verifying_contract: Address

    def separator(self) -> bytes:
        return keccak256(
            DOMAIN_TYPEHASH
            + keccak256(DOMAIN_NAME.encode())
            + keccak256(DOMAIN_VERSION.encode())
            + word(self.chain_id)
            + word(self.verifying_contract)
        )

    def digest(self, struct_hash: bytes) -> bytes:
        """What a signer signs for a struct hash."""
        return keccak256(b"\x19\x01" + self.separator() + struct_hash)

    def typed_data_domain(self) -> dict[str, Any]:
        return {
            "name": DOMAIN_NAME,
            "version": DOMAIN_VERSION,
            "chainId": self.chain_id,
            "verifyingContract": to_hex(self.verifying_contract),
        }


@dataclass(frozen=True)
class JobAuthorization:
    """What the caller signs. Field order is the EIP-712 order."""

    caller: Address
    nonce: int
    token: Address
    provider_a: Address
    provider_b: Address
    mid_provider: Address  # zero: the job has no middle rung
    trusted_provider: Address
    task_class: bytes
    spec_hash: bytes
    max_price_a: int
    max_price_b: int
    max_price_mid: int
    max_price_trusted: int
    max_fee_bps: int
    max_flat_fee: int  # the most the caller accepts as the contract's flat per-job fee, in token units
    budget: int
    reveal_deadline: int
    expiry: int

    @property
    def has_mid(self) -> bool:
        return self.mid_provider != ZERO_ADDRESS

    def values(self) -> tuple[int | bytes, ...]:
        return tuple(getattr(self, f.name) for f in fields(self))

    def job_key(self) -> bytes:
        return keccak256(JOB_AUTHORIZATION_TYPEHASH + b"".join(word(v) for v in self.values()))

    def to_json(self) -> dict[str, str]:
        return {f.name: _json_value(getattr(self, f.name)) for f in fields(self)}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> JobAuthorization:
        sizes = {"task_class": 32, "spec_hash": 32}
        values: dict[str, Any] = {}
        for f in fields(cls):
            raw = data[f.name]
            if f.type == "int":
                values[f.name] = _json_int(raw)
            else:
                values[f.name] = from_hex(raw, sizes.get(f.name, 20))
        return cls(**values)

    def typed_message(self) -> dict[str, Any]:
        """The EIP-712 `message` object, with the contract's field names."""
        names = [part.split(" ")[1] for part in JOB_AUTHORIZATION_TYPE[len("JobAuthorization(") : -1].split(",")]
        return {
            name: (value if isinstance(value, int) else to_hex(value))
            for name, value in zip(names, self.values(), strict=True)
        }


def _json_value(value: int | bytes) -> str:
    return str(value) if isinstance(value, int) else to_hex(value)


def _json_int(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ValueError("expected an integer or a decimal string")  # noqa: TRY004
    value = int(raw)
    if not 0 <= value < 2**256:
        raise ValueError("integer does not fit a uint256")
    return value


def _type_fields(type_string: str) -> list[dict[str, str]]:
    inner = type_string[type_string.index("(") + 1 : -1]
    return [{"type": part.split(" ")[0], "name": part.split(" ")[1]} for part in inner.split(",")]


def authorization_typed_data(domain: Domain, auth: JobAuthorization) -> dict[str, Any]:
    """The full EIP-712 document a wallet signs (`eth_signTypedData_v4`)."""
    return {
        "types": {
            "EIP712Domain": _type_fields(DOMAIN_TYPE),
            "JobAuthorization": _type_fields(JOB_AUTHORIZATION_TYPE),
        },
        "primaryType": "JobAuthorization",
        "domain": domain.typed_data_domain(),
        "message": auth.typed_message(),
    }


# ---- struct hashes ---------------------------------------------------------------------------


def commitment_of(job_key: bytes, provider: Address, answer_hash: bytes, salt: bytes) -> bytes:
    if len(job_key) != 32 or len(provider) != 20 or len(answer_hash) != 32 or len(salt) != 32:
        raise ValueError("commitment_of needs a 32-byte key, a 20-byte address and two 32-byte values")
    return keccak256(job_key + provider + answer_hash + salt)


def commit_hash(job_key: bytes, provider: Address, price: int, commitment: bytes) -> bytes:
    return keccak256(PROVIDER_COMMIT_TYPEHASH + word(job_key) + word(provider) + word(price) + word(commitment))


def reveal_hash(
    job_key: bytes, provider: Address, price: int, answer_hash: bytes, salt: bytes, counterparty_commitment: bytes
) -> bytes:
    return keccak256(
        PROVIDER_REVEAL_TYPEHASH
        + word(job_key)
        + word(provider)
        + word(price)
        + word(answer_hash)
        + word(salt)
        + word(counterparty_commitment)
    )


def trusted_hash(job_key: bytes, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes) -> bytes:
    """The trusted provider signs both low-cost commitments: they existed before it answered."""
    return keccak256(
        TRUSTED_ANSWER_TYPEHASH
        + word(job_key)
        + word(price)
        + word(commitment_a)
        + word(commitment_b)
        + word(answer_hash)
    )


def mid_hash(job_key: bytes, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes) -> bytes:
    """The mid provider signs the same fields as the trusted provider under another type hash, so that
    neither answer can stand in for the other."""
    return keccak256(
        MID_ANSWER_TYPEHASH + word(job_key) + word(price) + word(commitment_a) + word(commitment_b) + word(answer_hash)
    )


def half_fee(price: int, fee_bps: int) -> int:
    return price * fee_bps // 20000


def charge_for(price: int, fee_bps: int) -> int:
    """What the caller is charged when a provider with this price is paid."""
    return price + half_fee(price, fee_bps)


def budget_for(prices: Iterable[int], fee_bps: int, flat_fee: int = 0) -> int:
    """The most a job can charge its caller when every provider with one of these prices is paid: each
    price with the caller's half of the percentage fee, and the contract's flat per-job fee once. The one
    place, with `expected_event`, that says what a job costs beyond its providers' prices."""
    return sum(charge_for(price, fee_bps) for price in prices) + flat_fee


# ---- signatures ------------------------------------------------------------------------------


class Signer:
    """A secp256k1 key that signs 32-byte digests. The key never appears in a repr."""

    def __init__(self, private_key: bytes | str) -> None:
        from eth_account import Account

        self._account = Account.from_key(private_key)
        self.address: Address = bytes.fromhex(self._account.address[2:])

    def __repr__(self) -> str:
        return f"Signer({to_hex(self.address)})"

    def sign_digest(self, digest: bytes) -> bytes:
        """65 bytes: r || s || v, v in {27, 28}, low s."""
        signed = self._account.unsafe_sign_hash(digest)
        return bytes(signed.signature)


def recover(digest: bytes, signature: bytes) -> Address | None:
    """The address a signature recovers to, or None when the contract's secp256k1 path would refuse it."""
    if len(signature) == 64:
        r, vs = signature[:32], int.from_bytes(signature[32:], "big")
        v, s = (vs >> 255) + 27, vs & (2**255 - 1)
    elif len(signature) == 65:
        r, s, v = signature[:32], int.from_bytes(signature[32:64], "big"), signature[64]
    else:
        return None
    if s > _HALF_N or v not in (27, 28):
        return None
    from eth_account import Account

    try:
        address = Account._recover_hash(digest, vrs=(v, int.from_bytes(r, "big"), s))
    except Exception:  # noqa: BLE001 - any failure is "does not recover"
        return None
    return bytes.fromhex(address[2:])


def valid_signature(signer: Address, digest: bytes, signature: bytes) -> bool:
    return signer != ZERO_ADDRESS and recover(digest, signature) == signer


# ---- the settlement struct and its event -------------------------------------------------------


@dataclass(frozen=True)
class Settlement:
    """One job to settle, as the contract's `Settlement` struct."""

    auth: JobAuthorization
    price_a: int = 0
    answer_hash_a: bytes = ZERO32
    salt_a: bytes = ZERO32
    commitment_a: bytes = ZERO32
    price_b: int = 0
    answer_hash_b: bytes = ZERO32
    salt_b: bytes = ZERO32
    commitment_b: bytes = ZERO32
    price_mid: int = 0
    mid_hash: bytes = ZERO32
    price_trusted: int = 0
    trusted_hash: bytes = ZERO32
    caller_sig: bytes = b""
    sig_a: bytes = b""
    sig_b: bytes = b""
    mid_sig: bytes = b""
    trusted_sig: bytes = b""

    def commitments(self) -> tuple[bytes, bytes]:
        """The commitment the contract uses for A and for B: recomputed from the opening of a provider
        that revealed, the carried one otherwise."""
        a, key = self.auth, self.auth.job_key()
        return (
            commitment_of(key, a.provider_a, self.answer_hash_a, self.salt_a) if self.answer_hash_a != ZERO32 else self.commitment_a,
            commitment_of(key, a.provider_b, self.answer_hash_b, self.salt_b) if self.answer_hash_b != ZERO32 else self.commitment_b,
        )  # fmt: skip

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"auth": self.auth.to_json()}
        for f in fields(self)[1:]:
            out[f.name] = _json_value(getattr(self, f.name))
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Settlement:
        values: dict[str, Any] = {"auth": JobAuthorization.from_json(data["auth"])}
        for f in fields(cls)[1:]:
            values[f.name] = _json_int(data[f.name]) if f.type == "int" else from_hex(data[f.name])
        return cls(**values)

    def abi_tuple(self) -> tuple[Any, ...]:
        """The value `eth_abi` encodes for `SETTLEMENT_ABI_TYPE`."""
        auth = tuple(to_hex(v) if isinstance(v, bytes) and len(v) == 20 else v for v in self.auth.values())
        return (auth, *(getattr(self, f.name) for f in fields(self)[1:]))


AUTHORIZATION_ABI_TYPE = (
    "(address,uint256,address,address,address,address,address,bytes32,bytes32,uint256,uint256,uint256,uint256,"
    "uint256,uint256,uint256,uint256,uint256)"
)
SETTLEMENT_ABI_TYPE = (
    f"({AUTHORIZATION_ABI_TYPE},uint256,bytes32,bytes32,bytes32,uint256,bytes32,bytes32,bytes32,uint256,bytes32,"
    "uint256,bytes32,bytes,bytes,bytes,bytes,bytes)"
)


@dataclass(frozen=True)
class JobSettled:
    """The contract's `JobSettled` event: the only per-job record there is."""

    job_key: bytes
    caller: Address
    token: Address
    provider_a: Address
    provider_b: Address
    mid_provider: Address
    trusted_provider: Address
    task_class: bytes
    spec_hash: bytes
    final_hash: bytes
    outcome: Outcome
    flags: int
    paid_a: int
    paid_b: int
    paid_mid: int
    paid_trusted: int
    fee: int  # everything the treasury got: the percentage fees and the flat fee
    flat_fee: int = 0  # the flat per-job fee, which is part of `fee`

    @property
    def charged(self) -> int:
        return self.paid_a + self.paid_b + self.paid_mid + self.paid_trusted + self.fee

    def paid(self, provider: Address) -> int:
        """What the event credits to an address; zero for one that is not a party of the job."""
        parties = {
            self.provider_a: self.paid_a, self.provider_b: self.paid_b, self.trusted_provider: self.paid_trusted,
        }  # fmt: skip
        if self.mid_provider != ZERO_ADDRESS:
            parties[self.mid_provider] = self.paid_mid
        return parties.get(provider, 0)

    @property
    def decided_by(self) -> str:
        """Which rung decided: `low_cost` (the pair agreed), `mid`, `trusted`, or `nobody`."""
        return {
            Outcome.AGREED: "low_cost", Outcome.MID_DECIDED: "mid", Outcome.ESCALATED: "trusted",
            Outcome.UNRESOLVED: "nobody",
        }[self.outcome]  # fmt: skip


@dataclass(frozen=True)
class JobRejected:
    job_key: bytes
    reason: Reason


def expected_event(s: Settlement, fee_bps: int, flat_fee: int = 0) -> JobSettled:
    """The event a valid settlement produces: who is paid what. Mirrors steps 1 and 3 of `_settleOne`.
    `flat_fee` is the contract's `flatFee()`: charged once on every outcome but Unresolved.

    It does not check anything; `MemorySettlement` does. Use it to know a job's charge in advance.
    """
    a = s.auth
    revealed_a, revealed_b = s.answer_hash_a != ZERO32, s.answer_hash_b != ZERO32
    mid_answered, answered = s.mid_hash != ZERO32, s.trusted_hash != ZERO32
    flags = (
        (FLAG_REVEALED_A if revealed_a else 0) | (FLAG_REVEALED_B if revealed_b else 0)
        | (FLAG_MID_ANSWERED if mid_answered else 0)
    )  # fmt: skip
    paid = {"a": 0, "b": 0, "mid": 0, "trusted": 0}
    fee = 0
    final = ZERO32

    def pay(who: str, price: int) -> None:
        nonlocal fee
        half = half_fee(price, fee_bps)
        paid[who], fee = price - half, fee + 2 * half

    if revealed_a and revealed_b and s.answer_hash_a == s.answer_hash_b:
        outcome, final = Outcome.AGREED, s.answer_hash_a
    elif answered:
        outcome, final = Outcome.ESCALATED, s.trusted_hash
        pay("trusted", s.price_trusted)
    elif mid_answered and s.mid_hash in (s.answer_hash_a, s.answer_hash_b):
        outcome, final = Outcome.MID_DECIDED, s.mid_hash
    else:
        outcome = Outcome.UNRESOLVED
    if outcome is not Outcome.UNRESOLVED:
        fee += flat_fee
        if s.answer_hash_a == final:
            pay("a", s.price_a)
            flags |= FLAG_MATCHED_A
        if s.answer_hash_b == final:
            pay("b", s.price_b)
            flags |= FLAG_MATCHED_B
        if s.mid_hash == final:
            pay("mid", s.price_mid)
            flags |= FLAG_MID_MATCHED
    return JobSettled(
        job_key=a.job_key(), caller=a.caller, token=a.token, provider_a=a.provider_a, provider_b=a.provider_b,
        mid_provider=a.mid_provider, trusted_provider=a.trusted_provider, task_class=a.task_class,
        spec_hash=a.spec_hash, final_hash=final, outcome=outcome, flags=flags, paid_a=paid["a"], paid_b=paid["b"],
        paid_mid=paid["mid"], paid_trusted=paid["trusted"], fee=fee,
        flat_fee=flat_fee if outcome is not Outcome.UNRESOLVED else 0,
    )  # fmt: skip
