"""Where settlements go: an in-memory mirror of WorkSettlement for tests, and a chain backend that only
builds and simulates.

`MemorySettlement` applies the contract's checks in the contract's order, so a settlement it accepts
is one the contract accepts and a rejection carries the same `Reason`. `ChainSettlement` talks to a
JSON-RPC node, refuses any chain other than a local node (31337) or Tempo testnet (42431), and never
sends anything: `submit` simulates with `eth_call` and `eth_estimateGas` and returns the unsigned
transaction for an operator to sign and send.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

from .canonical import keccak256
from .model import Address
from .settlement import (
    AUTHORIZATION_ABI_TYPE,
    MAX_FEE_BPS,
    MAX_FLAT_FEE,
    MAX_LOCK,
    MAX_PRICE,
    MAX_TRUSTED_WINDOW,
    MIN_TRUSTED_WINDOW,
    SETTLEMENT_ABI_TYPE,
    ZERO32,
    ZERO_ADDRESS,
    Domain,
    JobAuthorization,
    JobRejected,
    JobSettled,
    Outcome,
    Reason,
    Settlement,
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

RESERVE_ADDRESS = bytes.fromhex("4d50500000000000000000000000000000000000")  # TIP-1034 precompile
ROLE_A, ROLE_B, ROLE_TRUSTED, ROLE_MID = 0, 1, 2, 3
DEFAULT_ADDRESS = bytes.fromhex("5e771e000000000000000000000000000000beef")  # in-memory only
ALLOWED_CHAIN_IDS = (31337, 42431)  # the default: a local node, Tempo testnet
TEMPO_MAINNET = 4217  # allowed only when the caller of `ChainSettlement` names it (see `allowed_chain_ids`)
VOUCHER_TYPEHASH = keccak256(b"Voucher(bytes32 channelId,uint96 cumulativeAmount)")
_RESERVE_DOMAIN_TYPEHASH = keccak256(
    b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
)


class SettlementError(Exception):
    """A call the contract would revert."""


class SettlementRejected(SettlementError):
    def __init__(self, job_key: bytes, reason: Reason) -> None:
        super().__init__(f"settlement rejected: {reason.name}")
        self.job_key = job_key
        self.reason = reason


@dataclass(frozen=True)
class UnsignedTransaction:
    """Built and simulated, not signed, not sent."""

    chain_id: int
    to: str
    data: str
    gas: int
    value: int = 0

    def to_json(self) -> dict[str, Any]:
        return {"chainId": self.chain_id, "to": self.to, "data": self.data, "gas": hex(self.gas), "value": "0x0"}


@dataclass(frozen=True)
class Submission:
    """What became of a batch.

    Memory backend: `settled` and `rejected` are what happened. Chain backend: nothing happened;
    `settled` holds the events the jobs that passed simulation would emit, `rejected` the jobs that
    failed it, and `transaction` the unsigned `settleBatch` call for the jobs that passed.
    """

    settled: tuple[JobSettled, ...]
    rejected: tuple[JobRejected, ...]
    transaction: UnsignedTransaction | None = None
    final: bool = True  # False when the batch was only simulated


class PostedEvidence(NamedTuple):
    """`postedEvidence(jobKey)`: what is on record for a job, zero where nothing was posted. The first two
    are the commitments that posted reveals open; the last two are struct hashes of posted answers."""

    commitment_a: bytes
    commitment_b: bytes
    mid_answer: bytes
    trusted_answer: bytes


class PostedAnswer(NamedTuple):
    """A mid or trusted answer as it was posted on-chain (`MidAnswerPosted`, `TrustedAnswerPosted`):
    everything a settlement needs to carry it."""

    price: int
    commitment_a: bytes
    commitment_b: bytes
    answer_hash: bytes
    signature: bytes


MID_ANSWER_POSTED_TOPIC = keccak256(b"MidAnswerPosted(bytes32,address,uint256,bytes32,bytes32,bytes32,bytes)")
TRUSTED_ANSWER_POSTED_TOPIC = keccak256(b"TrustedAnswerPosted(bytes32,address,uint256,bytes32,bytes32,bytes32,bytes)")


def encode_answer_posted(role: str, job_key: bytes, provider: Address, answer: PostedAnswer) -> dict[str, Any]:
    """The log of a posted mid ("mid") or trusted answer, as a node returns it. For stand-in nodes."""
    topic = MID_ANSWER_POSTED_TOPIC if role == "mid" else TRUSTED_ANSWER_POSTED_TOPIC
    padded = answer.signature + bytes(-len(answer.signature) % 32)
    data = (
        word(answer.price) + answer.commitment_a + answer.commitment_b + answer.answer_hash + word(160)
        + word(len(answer.signature)) + padded
    )  # fmt: skip
    return {"topics": [to_hex(topic), to_hex(job_key), to_hex(word(provider))], "data": to_hex(data)}


def decode_answer_posted(log: Any) -> PostedAnswer:
    data = from_hex(log["data"])
    if len(data) < 192:
        raise ValueError("an answer-posted log has at least six words of data")
    offset = int.from_bytes(data[128:160], "big")
    length = int.from_bytes(data[offset : offset + 32], "big")
    signature = data[offset + 32 : offset + 32 + length]
    if len(signature) != length:
        raise ValueError("the signature in the log is cut short")
    return PostedAnswer(int.from_bytes(data[:32], "big"), data[32:64], data[64:96], data[96:128], signature)


class SettlementBackend(Protocol):
    chain_id: int
    address: Address

    def now(self) -> int: ...
    def fee_bps(self) -> int: ...
    def flat_fee(self) -> int: ...
    def max_credit_per_account(self) -> int: ...
    def max_total_per_token(self) -> int: ...
    def total_credit(self, token: Address) -> int: ...
    def trusted_window(self) -> int: ...
    def credit_of(self, token: Address, account: Address) -> int: ...
    def locked_until(self, token: Address, account: Address) -> int: ...
    def is_nonce_used(self, caller: Address, nonce: int) -> bool: ...
    def nonce_snapshot(self, caller: Address, nonce: int) -> tuple[bool, int]:
        """(whether the nonce is used, the timestamp of the block that answer was read at): one snapshot."""
        ...
    def is_trusted_provider(self, provider: Address) -> bool: ...
    def is_mid_provider(self, provider: Address) -> bool: ...
    def submit(self, jobs: Sequence[Settlement], strict: bool = False) -> Submission: ...
    def settled_event(self, job_key: bytes) -> JobSettled | None: ...
    def posted_evidence(self, job_key: bytes) -> PostedEvidence: ...
    def posted_answer(self, job_key: bytes, role: str) -> PostedAnswer | None: ...
    def post_trusted_answer(
        self, auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes,
        trusted_sig: bytes,
    ) -> UnsignedTransaction | None: ...  # fmt: skip
    def post_mid_answer(
        self, auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes,
        mid_sig: bytes,
    ) -> UnsignedTransaction | None: ...  # fmt: skip


# ---- TIP-1034 channels, as far as `pull` needs them ---------------------------------------------


@dataclass(frozen=True)
class ChannelDescriptor:
    payer: Address
    payee: Address
    operator: Address
    token: Address
    salt: bytes
    authorized_signer: Address = ZERO_ADDRESS
    expiring_nonce_hash: bytes = ZERO32

    def channel_id(self, chain_id: int, reserve: Address = RESERVE_ADDRESS) -> bytes:
        parts = (self.payer, self.payee, self.operator, self.token, self.salt, self.authorized_signer)
        return keccak256(
            b"".join(word(p) for p in parts) + word(self.expiring_nonce_hash) + word(reserve) + word(chain_id)
        )

    @property
    def signer(self) -> Address:
        return self.payer if self.authorized_signer == ZERO_ADDRESS else self.authorized_signer


def voucher_digest(channel_id: bytes, cumulative_amount: int, chain_id: int, reserve: Address = RESERVE_ADDRESS) -> bytes:
    """What the payer signs for a cumulative voucher (domain "TIP20 Channel Reserve", version "1")."""
    separator = keccak256(
        _RESERVE_DOMAIN_TYPEHASH
        + keccak256(b"TIP20 Channel Reserve")
        + keccak256(b"1")
        + word(chain_id)
        + word(reserve)
    )
    struct = keccak256(VOUCHER_TYPEHASH + word(channel_id) + word(cumulative_amount))
    return keccak256(b"\x19\x01" + separator + struct)


@dataclass
class _Channel:
    descriptor: ChannelDescriptor
    deposit: int
    settled: int = 0


@dataclass
class _Account:
    balance: int = 0
    locked_until: int = 0


# ---- the in-memory mirror ------------------------------------------------------------------------


class MemorySettlement:
    """WorkSettlement in memory. Tokens are numbers: `deposit` creates credit, `withdraw` removes it."""

    def __init__(
        self,
        *,
        chain_id: int = 31337,
        address: Address = DEFAULT_ADDRESS,
        treasury: Address,
        fee_bps: int = 200,
        trusted_window: int = MIN_TRUSTED_WINDOW,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if treasury == ZERO_ADDRESS:
            raise SettlementError("ZeroAddress")
        if not 0 <= fee_bps <= MAX_FEE_BPS:
            raise SettlementError("FeeTooHigh")
        if not MIN_TRUSTED_WINDOW <= trusted_window <= MAX_TRUSTED_WINDOW:
            raise SettlementError("TrustedWindowOutOfRange")
        self.chain_id = chain_id
        self.address = address
        self.domain = Domain(chain_id, address)
        self.treasury = treasury
        self._fee_bps = fee_bps
        self._flat_fee = 0
        self._caps = (0, 0)  # maxCreditPerAccount, maxTotalPerToken; zero: no cap
        self._trusted_window = trusted_window
        self._clock = clock
        self.paused = False
        self._accounts: dict[tuple[Address, Address], _Account] = {}
        self._nonces: set[tuple[Address, int]] = set()
        self._tokens: set[Address] = set()
        self._trusted: set[Address] = set()
        self._mid: set[Address] = set()
        # job key -> role (0 A, 1 B, 2 trusted, 3 mid) -> what was posted in time: the commitment a posted
        # reveal opens, or the struct hash of a posted trusted or mid answer.
        self._posted: dict[bytes, dict[int, bytes]] = {}
        self._answers: dict[bytes, dict[int, PostedAnswer]] = {}  # what the answer-posted events carry
        self._channels: dict[bytes, _Channel] = {}
        self.events: list[JobSettled | JobRejected] = []
        self._settled: dict[bytes, JobSettled] = {}
        self.received: dict[Address, int] = {}  # tokens that came in, per token
        self.sent: dict[Address, int] = {}  # tokens that went out, per token

    # -- owner --

    def set_token_allowed(self, token: Address, allowed: bool = True) -> None:
        (self._tokens.add if allowed else self._tokens.discard)(token)

    def set_trusted_provider(self, provider: Address, allowed: bool = True) -> None:
        (self._trusted.add if allowed else self._trusted.discard)(provider)

    def set_mid_provider(self, provider: Address, allowed: bool = True) -> None:
        (self._mid.add if allowed else self._mid.discard)(provider)

    def set_fee_bps(self, fee_bps: int) -> None:
        if not 0 <= fee_bps <= MAX_FEE_BPS:
            raise SettlementError("FeeTooHigh")
        self._fee_bps = fee_bps

    # -- views --

    def now(self) -> int:
        return int(self._clock())

    def fee_bps(self) -> int:
        return self._fee_bps

    def set_flat_fee(self, flat_fee: int) -> None:
        if not 0 <= flat_fee <= MAX_FLAT_FEE:
            raise SettlementError("FlatFeeTooHigh")
        self._flat_fee = flat_fee

    def flat_fee(self) -> int:
        return self._flat_fee

    def set_caps(self, max_credit_per_account: int, max_total_per_token: int) -> None:
        """`setCaps`: limits on money coming in; zero means no limit."""
        self._caps = (max_credit_per_account, max_total_per_token)

    def max_credit_per_account(self) -> int:
        return self._caps[0]

    def max_total_per_token(self) -> int:
        return self._caps[1]

    def trusted_window(self) -> int:
        return self._trusted_window

    def credit_of(self, token: Address, account: Address) -> int:
        return self._account(token, account).balance

    def locked_until(self, token: Address, account: Address) -> int:
        return self._account(token, account).locked_until

    def is_nonce_used(self, caller: Address, nonce: int) -> bool:
        return (caller, nonce) in self._nonces

    def nonce_snapshot(self, caller: Address, nonce: int) -> tuple[bool, int]:
        return self.is_nonce_used(caller, nonce), self.now()

    def is_trusted_provider(self, provider: Address) -> bool:
        return provider in self._trusted

    def is_mid_provider(self, provider: Address) -> bool:
        return provider in self._mid

    def settled_event(self, job_key: bytes) -> JobSettled | None:
        return self._settled.get(job_key)

    def total_credit(self, token: Address) -> int:
        """`totalCredit(token)`: the sum of all credits of the token."""
        return sum(account.balance for (tok, _), account in self._accounts.items() if tok == token)

    def _account(self, token: Address, account: Address) -> _Account:
        return self._accounts.setdefault((token, account), _Account())

    # -- money in and out --

    def deposit(self, account: Address, token: Address, amount: int) -> None:
        if self.paused:
            raise SettlementError("SettlementsPaused")
        if token not in self._tokens:
            raise SettlementError("TokenNotAllowed")
        self._credit(token, account, amount)

    def _credit(self, token: Address, account: Address, amount: int) -> None:
        """`_creditInflow`: the only place where credit is created, and where the caps are checked."""
        if amount == 0:
            return
        per_account, per_token = self._caps
        if per_account and self._account(token, account).balance + amount > per_account:
            raise SettlementError("AccountCapExceeded")
        if per_token and self.total_credit(token) + amount > per_token:
            raise SettlementError("TotalCapExceeded")
        self._account(token, account).balance += amount
        self.received[token] = self.received.get(token, 0) + amount

    def withdraw(self, account: Address, token: Address, amount: int) -> None:
        acct = self._account(token, account)
        if self.now() < acct.locked_until:
            raise SettlementError("CreditIsLocked")
        if amount > acct.balance:
            raise SettlementError("InsufficientCredit")
        acct.balance -= amount
        self.sent[token] = self.sent.get(token, 0) + amount

    def lock(self, account: Address, token: Address, until: int) -> None:
        acct = self._account(token, account)
        if until <= acct.locked_until or until > self.now() + MAX_LOCK:
            raise SettlementError("LockOutOfRange")
        acct.locked_until = until

    def open_channel(self, payer: Address, token: Address, deposit: int, salt: bytes = ZERO32) -> ChannelDescriptor:
        """Stands in for the reserve's `open`: a channel whose payee is this contract, no operator."""
        descriptor = ChannelDescriptor(payer, self.address, ZERO_ADDRESS, token, salt)
        channel_id = descriptor.channel_id(self.chain_id)
        if channel_id in self._channels:
            raise SettlementError("channel exists")
        self._channels[channel_id] = _Channel(descriptor, deposit)
        return descriptor

    def pull(self, descriptor: ChannelDescriptor, cumulative_amount: int, signature: bytes) -> int:
        """Redeems a voucher into the payer's credit. Returns what arrived."""
        if self.paused:
            raise SettlementError("SettlementsPaused")
        if descriptor.payee != self.address:
            raise SettlementError("NotPayee")
        if descriptor.operator != ZERO_ADDRESS:
            raise SettlementError("OperatorNotSupported")
        if descriptor.token not in self._tokens:
            raise SettlementError("TokenNotAllowed")
        channel_id = descriptor.channel_id(self.chain_id)
        channel = self._channels.get(channel_id)
        if channel is None:
            raise SettlementError("unknown channel")
        if cumulative_amount > channel.deposit:
            raise SettlementError("voucher exceeds the deposit")
        if not valid_signature(descriptor.signer, voucher_digest(channel_id, cumulative_amount, self.chain_id), signature):
            raise SettlementError("bad voucher signature")
        received = max(0, cumulative_amount - channel.settled)
        self._credit(descriptor.token, descriptor.payer, received)  # a cap refuses here: the channel is untouched
        channel.settled = max(channel.settled, cumulative_amount)
        return received

    # -- settlement --

    def post_reveal(
        self, sender: Address, auth: JobAuthorization, price: int, answer_hash: bytes, salt: bytes,
        counterparty_price: int, counterparty_commitment: bytes, reveal_sig: bytes, commit_sig: bytes,
        counterparty_commit_sig: bytes,
    ) -> None:  # fmt: skip
        """`postReveal`: the provider itself records, before the reveal deadline, the commitment its
        reveal opens. It needs its own signed commit over that commitment and the counterparty's."""
        is_a = sender == auth.provider_a
        if not is_a and sender != auth.provider_b:
            raise SettlementError("NotAProvider")
        if self.now() >= auth.reveal_deadline:
            raise SettlementError("RevealDeadlinePassed")
        if answer_hash == ZERO32 or counterparty_commitment == ZERO32:
            raise SettlementError("InvalidEvidence")
        job_key = auth.job_key()
        other = auth.provider_b if is_a else auth.provider_a
        commitment = commitment_of(job_key, sender, answer_hash, salt)
        digest = self.domain.digest
        reveal = digest(reveal_hash(job_key, sender, price, answer_hash, salt, counterparty_commitment))
        own = digest(commit_hash(job_key, sender, price, commitment))
        theirs = digest(commit_hash(job_key, other, counterparty_price, counterparty_commitment))
        if not (
            valid_signature(sender, reveal, reveal_sig)
            and valid_signature(sender, own, commit_sig)
            and valid_signature(other, theirs, counterparty_commit_sig)
        ):
            raise SettlementError("InvalidEvidence")
        if self.is_nonce_used(auth.caller, auth.nonce):
            raise SettlementRejected(job_key, Reason.NONCE_USED)
        self._posted.setdefault(job_key, {})[ROLE_A if is_a else ROLE_B] = commitment

    def post_trusted_answer(
        self, auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes,
        trusted_sig: bytes,
    ) -> None:  # fmt: skip
        """`postTrustedAnswer`: anyone holding the signed answer records it before the window ends."""
        if auth.trusted_provider not in self._trusted:
            raise SettlementError("InvalidEvidence")
        struct = trusted_hash(auth.job_key(), price, commitment_a, commitment_b, answer_hash)
        self._record_answer(
            auth, ROLE_TRUSTED, auth.trusted_provider, auth.max_price_trusted, price, commitment_a, commitment_b,
            answer_hash, struct, trusted_sig,
        )  # fmt: skip

    def post_mid_answer(
        self, auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes,
        mid_sig: bytes,
    ) -> None:  # fmt: skip
        """`postMidAnswer`: the same for the job's mid provider."""
        if auth.mid_provider == ZERO_ADDRESS or auth.mid_provider not in self._mid:
            raise SettlementError("InvalidEvidence")
        struct = mid_hash(auth.job_key(), price, commitment_a, commitment_b, answer_hash)
        self._record_answer(
            auth, ROLE_MID, auth.mid_provider, auth.max_price_mid, price, commitment_a, commitment_b, answer_hash,
            struct, mid_sig,
        )  # fmt: skip

    def _record_answer(
        self, auth: JobAuthorization, role: int, provider: Address, max_price: int, price: int, commitment_a: bytes,
        commitment_b: bytes, answer_hash: bytes, struct: bytes, signature: bytes,
    ) -> None:  # fmt: skip
        """`_recordAnswer` and the checks its two callers make before it, in the contract's order."""
        if answer_hash == ZERO32 or commitment_a == ZERO32 or commitment_b == ZERO32:
            raise SettlementError("InvalidEvidence")
        if self.now() >= auth.expiry or self._window_over(auth):
            raise SettlementError("TrustedWindowPassed")
        if price > max_price or price > MAX_PRICE:
            raise SettlementError("InvalidEvidence")
        if not valid_signature(provider, self.domain.digest(struct), signature):
            raise SettlementError("InvalidEvidence")
        job_key = auth.job_key()
        if self.is_nonce_used(auth.caller, auth.nonce):
            raise SettlementRejected(job_key, Reason.NONCE_USED)
        self._posted.setdefault(job_key, {})[role] = struct
        self._answers.setdefault(job_key, {})[role] = PostedAnswer(price, commitment_a, commitment_b, answer_hash, signature)

    def posted_answer(self, job_key: bytes, role: str) -> PostedAnswer | None:
        """The posted mid ("mid") or trusted ("trusted") answer of a job, as its event carries it."""
        return self._answers.get(job_key, {}).get(ROLE_MID if role == "mid" else ROLE_TRUSTED)

    def posted_evidence(self, job_key: bytes) -> PostedEvidence:
        posted = self._posted.get(job_key, {})
        return PostedEvidence(
            posted.get(ROLE_A, ZERO32), posted.get(ROLE_B, ZERO32), posted.get(ROLE_MID, ZERO32),
            posted.get(ROLE_TRUSTED, ZERO32),
        )  # fmt: skip

    def clear_evidence(self, auth: JobAuthorization) -> None:
        if not self.is_nonce_used(auth.caller, auth.nonce):
            raise SettlementError("InvalidEvidence")
        self._posted.pop(auth.job_key(), None)

    def _window_over(self, auth: JobAuthorization) -> bool:
        """`_windowOver`: true from T = revealDeadline + trustedWindow on."""
        now = self.now()
        return now >= auth.reveal_deadline and now - auth.reveal_deadline >= self._trusted_window

    def settle(self, s: Settlement) -> JobSettled:
        if self.paused:
            raise SettlementError("SettlementsPaused")
        result = self._settle_one(s)
        if isinstance(result, JobRejected):
            raise SettlementRejected(result.job_key, result.reason)
        return result

    def submit(self, jobs: Sequence[Settlement], strict: bool = False) -> Submission:
        """`settleBatch`. With `strict` the first invalid job raises and nothing is applied."""
        if self.paused:
            raise SettlementError("SettlementsPaused")
        if strict:
            snapshot = self._snapshot()
        settled: list[JobSettled] = []
        rejected: list[JobRejected] = []
        for job in jobs:
            result = self._settle_one(job)
            if isinstance(result, JobRejected):
                if strict:
                    self._restore(snapshot)
                    raise SettlementRejected(result.job_key, result.reason)
                rejected.append(result)
                self.events.append(result)
            else:
                settled.append(result)
        return Submission(tuple(settled), tuple(rejected))

    def _snapshot(self) -> tuple[Any, ...]:
        accounts = {key: _Account(a.balance, a.locked_until) for key, a in self._accounts.items()}
        posted = {k: dict(v) for k, v in self._posted.items()}
        return accounts, set(self._nonces), list(self.events), dict(self._settled), posted, set(self._mid), set(self._trusted)

    def _restore(self, snapshot: tuple[Any, ...]) -> None:
        self._accounts, self._nonces, self.events, self._settled, self._posted, self._mid, self._trusted = snapshot

    def _settle_one(self, s: Settlement) -> JobSettled | JobRejected:
        """`_settleOne`: every check in the contract's order, then the writes."""
        a = s.auth
        job_key = a.job_key()
        now = self.now()
        fee_bps = self._fee_bps

        def no(reason: Reason) -> JobRejected:
            return JobRejected(job_key, reason)

        # 1. Checks that need no signature and no storage, and the outcome.
        if now >= a.expiry:
            return no(Reason.EXPIRED)
        parties = [a.caller, a.provider_a, a.provider_b, a.trusted_provider] + ([a.mid_provider] if a.has_mid else [])
        if len(set(parties)) != len(parties):
            return no(Reason.PARTIES_NOT_DISTINCT)
        if fee_bps > a.max_fee_bps:
            return no(Reason.FEE_ABOVE_MAX)
        if self._flat_fee > a.max_flat_fee:
            return no(Reason.FLAT_FEE_ABOVE_MAX)
        revealed_a, revealed_b = s.answer_hash_a != ZERO32, s.answer_hash_b != ZERO32
        mid_answered, answered = s.mid_hash != ZERO32, s.trusted_hash != ZERO32
        window_over = False
        if revealed_a and revealed_b and s.answer_hash_a == s.answer_hash_b:
            if mid_answered:
                return no(Reason.UNNEEDED_MID_ANSWER)
            if answered:
                return no(Reason.UNNEEDED_TRUSTED_ANSWER)
        else:
            if not (revealed_a and revealed_b) and now < a.reveal_deadline:
                return no(Reason.REVEAL_DEADLINE_NOT_REACHED)
            if mid_answered and not a.has_mid:
                return no(Reason.NO_MID_PROVIDER)
            window_over = self._window_over(a)
            decided = answered or (mid_answered and s.mid_hash in (s.answer_hash_a, s.answer_hash_b))
            if not decided and not window_over:
                return no(Reason.TRUSTED_WINDOW_NOT_OVER)
        if (
            (revealed_a and (s.price_a > a.max_price_a or s.price_a > MAX_PRICE))
            or (revealed_b and (s.price_b > a.max_price_b or s.price_b > MAX_PRICE))
            or (mid_answered and (s.price_mid > a.max_price_mid or s.price_mid > MAX_PRICE))
            or (answered and (s.price_trusted > a.max_price_trusted or s.price_trusted > MAX_PRICE))
        ):
            return no(Reason.PRICE_ABOVE_MAX)

        # 2. Signatures.
        digest = self.domain.digest
        if not valid_signature(a.caller, digest(job_key), s.caller_sig):
            return no(Reason.BAD_CALLER_SIGNATURE)
        commitment_a, commitment_b = s.commitments()
        if commitment_a == ZERO32 or commitment_b == ZERO32:
            return no(Reason.ZERO_COMMITMENT)
        hash_a = (
            reveal_hash(job_key, a.provider_a, s.price_a, s.answer_hash_a, s.salt_a, commitment_b)
            if revealed_a
            else commit_hash(job_key, a.provider_a, s.price_a, commitment_a)
        )
        if not valid_signature(a.provider_a, digest(hash_a), s.sig_a):
            return no(Reason.BAD_SIGNATURE_A)
        hash_b = (
            reveal_hash(job_key, a.provider_b, s.price_b, s.answer_hash_b, s.salt_b, commitment_a)
            if revealed_b
            else commit_hash(job_key, a.provider_b, s.price_b, commitment_b)
        )
        if not valid_signature(a.provider_b, digest(hash_b), s.sig_b):
            return no(Reason.BAD_SIGNATURE_B)
        mid_answer = trusted_answer = ZERO32
        if mid_answered:
            if a.mid_provider not in self._mid:
                return no(Reason.MID_PROVIDER_NOT_ALLOWED)
            mid_answer = mid_hash(job_key, s.price_mid, commitment_a, commitment_b, s.mid_hash)
            if not valid_signature(a.mid_provider, digest(mid_answer), s.mid_sig):
                return no(Reason.BAD_MID_SIGNATURE)
        if answered:
            if a.trusted_provider not in self._trusted:
                return no(Reason.TRUSTED_PROVIDER_NOT_ALLOWED)
            trusted_answer = trusted_hash(job_key, s.price_trusted, commitment_a, commitment_b, s.trusted_hash)
            if not valid_signature(a.trusted_provider, digest(trusted_answer), s.trusted_sig):
                return no(Reason.BAD_TRUSTED_SIGNATURE)

        # 3. Who is paid what.
        event = expected_event(s, fee_bps, self._flat_fee)
        charge = event.charged
        if charge > a.budget:
            return no(Reason.OVER_BUDGET)

        # 4. Storage checks, then writes.
        if (a.caller, a.nonce) in self._nonces:
            return no(Reason.NONCE_USED)
        if event.outcome is not Outcome.AGREED:
            # `_checkEvidence`. A reveal is claimed missing although that provider posted the reveal of
            # this very commitment; then, for the mid and the trusted answer alike: the answer carried
            # must be the one on record, except that before T one may be carried while none is on record.
            posted = self._posted.get(job_key, {})
            if (not revealed_a and posted.get(ROLE_A) == commitment_a) or (not revealed_b and posted.get(ROLE_B) == commitment_b):
                return no(Reason.EVIDENCE_CONTRADICTS)
            if a.has_mid:
                on_record = posted.get(ROLE_MID, ZERO32)
                if on_record != mid_answer:
                    if on_record != ZERO32:
                        return no(Reason.MID_ANSWER_POSTED)
                    if window_over:
                        return no(Reason.MID_ANSWER_LATE)
            on_record = posted.get(ROLE_TRUSTED, ZERO32)
            if on_record != trusted_answer:
                if on_record != ZERO32:
                    return no(Reason.TRUSTED_ANSWER_POSTED)
                if window_over:
                    return no(Reason.TRUSTED_ANSWER_LATE)
        if charge:
            payer = self._account(a.token, a.caller)
            if payer.balance < charge:
                return no(Reason.INSUFFICIENT_CREDIT)
            payer.balance -= charge
            self._account(a.token, a.provider_a).balance += event.paid_a
            self._account(a.token, a.provider_b).balance += event.paid_b
            if event.paid_mid:
                self._account(a.token, a.mid_provider).balance += event.paid_mid
            self._account(a.token, a.trusted_provider).balance += event.paid_trusted
            self._account(a.token, self.treasury).balance += event.fee
        self._nonces.add((a.caller, a.nonce))
        self.events.append(event)
        self._settled[job_key] = event
        return event


# ---- the chain backend: build and simulate only ---------------------------------------------------

Rpc = Callable[[str, list[Any]], Any]


class RpcError(SettlementError):
    def __init__(self, message: str, data: str | None = None) -> None:
        super().__init__(message)
        self.data = data


def http_rpc(url: str, timeout: float = 20.0) -> Rpc:
    """A JSON-RPC caller over HTTP. Only used when an operator points the service at a node."""
    import httpx

    def call(method: str, params: list[Any]) -> Any:
        response = httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
        body = response.json()
        if "error" in body:
            error = body["error"]
            data = error.get("data")
            raise RpcError(str(error.get("message", "rpc error")), data if isinstance(data, str) else None)
        return body["result"]

    return call


def selector(signature: str) -> bytes:
    return keccak256(signature.encode())[:4]


REJECTED_SELECTOR = selector("SettlementRejected(bytes32,uint8)")
SETTLE = selector(f"settle({SETTLEMENT_ABI_TYPE})")
SETTLE_BATCH = selector(f"settleBatch({SETTLEMENT_ABI_TYPE}[],bool)")
DESCRIPTOR_ABI_TYPE = "(address,address,address,address,bytes32,address,bytes32)"
PULL = selector(f"pull({DESCRIPTOR_ABI_TYPE},uint96,bytes)")
PULL_REQUEST_ABI_TYPE = f"({DESCRIPTOR_ABI_TYPE},uint96,bytes)"
PULL_AND_SETTLE = selector(f"pullAndSettleBatch({PULL_REQUEST_ABI_TYPE}[],{SETTLEMENT_ABI_TYPE}[],bool)")
COMPUTE_CHANNEL_ID = selector("computeChannelId(address,address,address,address,bytes32,address,bytes32)")
GET_VOUCHER_DIGEST = selector("getVoucherDigest(bytes32,uint96)")
POST_REVEAL_TYPES = [AUTHORIZATION_ABI_TYPE, "uint256", "bytes32", "bytes32", "uint256", "bytes32", "bytes", "bytes", "bytes"]
POST_REVEAL = selector(f"postReveal({','.join(POST_REVEAL_TYPES)})")
POST_TRUSTED_TYPES = [AUTHORIZATION_ABI_TYPE, "uint256", "bytes32", "bytes32", "bytes32", "bytes"]
POST_TRUSTED_ANSWER = selector(f"postTrustedAnswer({','.join(POST_TRUSTED_TYPES)})")
POST_MID_ANSWER = selector(f"postMidAnswer({','.join(POST_TRUSTED_TYPES)})")
POSTED_EVIDENCE = selector("postedEvidence(bytes32)")
Voucher = tuple[ChannelDescriptor, int, bytes]  # descriptor, cumulative amount, the payer's signature


def _auth_tuple(auth: JobAuthorization) -> tuple[Any, ...]:
    return tuple(to_hex(v) if isinstance(v, bytes) and len(v) == 20 else v for v in auth.values())


def post_reveal_calldata(
    auth: JobAuthorization, price: int, answer_hash: bytes, salt: bytes, counterparty_price: int,
    counterparty_commitment: bytes, reveal_sig: bytes, commit_sig: bytes, counterparty_commit_sig: bytes,
) -> bytes:  # fmt: skip
    """Calldata of `postReveal`, which the revealing provider itself must send before the reveal deadline."""
    from eth_abi.abi import encode

    values = [_auth_tuple(auth), price, answer_hash, salt, counterparty_price, counterparty_commitment,
              reveal_sig, commit_sig, counterparty_commit_sig]  # fmt: skip
    return POST_REVEAL + encode(POST_REVEAL_TYPES, values)


def post_trusted_answer_calldata(
    auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes, trusted_sig: bytes
) -> bytes:
    """Calldata of `postTrustedAnswer`, which anyone may send before the trusted window ends."""
    from eth_abi.abi import encode

    return POST_TRUSTED_ANSWER + encode(
        POST_TRUSTED_TYPES, [_auth_tuple(auth), price, commitment_a, commitment_b, answer_hash, trusted_sig]
    )


def post_mid_answer_calldata(
    auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes, mid_sig: bytes
) -> bytes:
    """Calldata of `postMidAnswer` (same arguments as `postTrustedAnswer`), which anyone may send before T."""
    from eth_abi.abi import encode

    return POST_MID_ANSWER + encode(
        POST_TRUSTED_TYPES, [_auth_tuple(auth), price, commitment_a, commitment_b, answer_hash, mid_sig]
    )


def _descriptor_tuple(descriptor: ChannelDescriptor) -> tuple[Any, ...]:
    return (
        to_hex(descriptor.payer), to_hex(descriptor.payee), to_hex(descriptor.operator), to_hex(descriptor.token),
        descriptor.salt, to_hex(descriptor.authorized_signer), descriptor.expiring_nonce_hash,
    )  # fmt: skip


class ChainSettlement:
    """Reads the contract, simulates settlements, returns unsigned transactions. It cannot send.

    There is no method here that signs or broadcasts, and the constructor refuses every chain that is
    not in `allowed_chain_ids`, whatever the node says it is. By default those are 31337 and 42431;
    mainnet (4217) has to be named by whoever constructs this, which the service and the provider do only
    on an explicit setting.
    """

    def __init__(
        self, rpc: Rpc, address: Address, sender: Address = ZERO_ADDRESS, allowed_chain_ids: Sequence[int] = ALLOWED_CHAIN_IDS
    ) -> None:
        chain_id = int(rpc("eth_chainId", []), 16)
        if chain_id not in allowed_chain_ids:
            raise SettlementError(f"chain {chain_id} is not allowed: only {tuple(allowed_chain_ids)}")
        self._rpc = rpc
        self.chain_id = chain_id
        self.address = address
        self.log_lookback_blocks = 99_000  # how far back `posted_answer` looks: public nodes refuse over 100,000
        self.sender = sender  # the `from` used in simulations; any address, it signs nothing
        self.domain = Domain(chain_id, address)
        self._simulated: dict[bytes, JobSettled] = {}
        # Governance settings (fees, the trusted window, the provider allowlists) change only by an owner
        # transaction. A reader that sets this keeps each value for that many seconds instead of reading it
        # again for every job; zero, the default, reads every time.
        self.governance_cache_seconds = 0.0
        self._governance: dict[tuple[str, bytes], tuple[float, int]] = {}

    def _governed(self, signature: str, *args: int | bytes) -> int:
        if self.governance_cache_seconds <= 0:
            return self._view(signature, *args)
        key = (signature, b"".join(word(a) for a in args))
        now = time.monotonic()
        held = self._governance.get(key)
        if held is not None and now - held[0] < self.governance_cache_seconds:
            return held[1]
        value = self._view(signature, *args)
        self._governance[key] = (now, value)
        return value

    def _call(self, data: bytes) -> bytes:
        result = self._rpc("eth_call", [{"from": to_hex(self.sender), "to": to_hex(self.address), "data": to_hex(data)}, "latest"])
        return from_hex(result)

    def _reserve(self, data: bytes) -> bytes:
        call = {"from": to_hex(self.sender), "to": to_hex(RESERVE_ADDRESS), "data": to_hex(data)}
        return from_hex(self._rpc("eth_call", [call, "latest"]))

    def channel_id(self, descriptor: ChannelDescriptor) -> bytes:
        """The channel id as the reserve itself computes it (`computeChannelId`)."""
        d = descriptor
        fields = (d.payer, d.payee, d.operator, d.token, d.salt, d.authorized_signer, d.expiring_nonce_hash)
        return self._reserve(COMPUTE_CHANNEL_ID + b"".join(word(f) for f in fields))[:32]

    def voucher_digest(self, channel_id: bytes, cumulative_amount: int) -> bytes:
        """What the payer signs, read from the reserve (`getVoucherDigest`)."""
        return self._reserve(GET_VOUCHER_DIGEST + word(channel_id) + word(cumulative_amount))[:32]

    def voucher_valid(self, descriptor: ChannelDescriptor, cumulative_amount: int, signature: bytes) -> bool:
        """Whether the channel's signer signed the reserve's digest. The testnet reserve has no
        `verifyVoucher`, so the signer is recovered here; secp256k1 signers only."""
        digest = self.voucher_digest(self.channel_id(descriptor), cumulative_amount)
        return len(digest) == 32 and valid_signature(descriptor.signer, digest, signature)

    def _view(self, signature: str, *args: int | bytes) -> int:
        return int.from_bytes(self._call(selector(signature) + b"".join(word(a) for a in args)), "big")

    def now(self) -> int:
        block = self._rpc("eth_getBlockByNumber", ["latest", False])
        return int(block["timestamp"], 16)

    def fee_bps(self) -> int:
        return self._governed("feeBps()")

    def flat_fee(self) -> int:
        return self._governed("flatFee()")

    def max_credit_per_account(self) -> int:
        return self._view("maxCreditPerAccount()")

    def max_total_per_token(self) -> int:
        return self._view("maxTotalPerToken()")

    def total_credit(self, token: Address) -> int:
        return self._view("totalCredit(address)", token)

    def trusted_window(self) -> int:
        return self._governed("trustedWindow()")

    def credit_of(self, token: Address, account: Address) -> int:
        return self._view("creditOf(address,address)", token, account)

    def locked_until(self, token: Address, account: Address) -> int:
        return self._view("lockedUntil(address,address)", token, account)

    def is_nonce_used(self, caller: Address, nonce: int) -> bool:
        return self._nonce_used_at(caller, nonce, "latest")

    def nonce_snapshot(self, caller: Address, nonce: int) -> tuple[bool, int]:
        """Reads one block, then the nonce AT that block (by number), so that the time and the answer come
        from the same state even behind a load-balanced RPC whose nodes lag each other. A node that lacks
        the block fails the call, which decides nothing."""
        block = self._rpc("eth_getBlockByNumber", ["latest", False])
        number, timestamp = block["number"], int(block["timestamp"], 16)
        return self._nonce_used_at(caller, nonce, number), timestamp

    def _nonce_used_at(self, caller: Address, nonce: int, block: str) -> bool:
        # Strict: refunds depend on a "no". An empty or malformed answer (a node without the contract's state,
        # a proxy that swallowed the call) must be an error, never read as zero.
        data = selector("isNonceUsed(address,uint256)") + word(caller) + word(nonce)
        call = {"from": to_hex(self.sender), "to": to_hex(self.address), "data": to_hex(data)}
        result = from_hex(self._rpc("eth_call", [call, block]))
        if len(result) != 32 or int.from_bytes(result, "big") > 1:
            raise SettlementError(f"isNonceUsed returned {len(result)} bytes, not one boolean word")
        return result[31] == 1

    def is_trusted_provider(self, provider: Address) -> bool:
        return bool(self._governed("isTrustedProvider(address)", provider))

    def is_mid_provider(self, provider: Address) -> bool:
        return bool(self._governed("isMidProvider(address)", provider))

    def settled_event(self, job_key: bytes) -> JobSettled | None:
        """Only what this object simulated. Reading real `JobSettled` logs is the caller SDK's job."""
        return self._simulated.get(job_key)

    def posted_evidence(self, job_key: bytes) -> PostedEvidence:
        """`postedEvidence`: the commitments opened by posted reveals of A and B, then the struct hashes of
        the posted mid answer and the posted trusted answer."""
        raw = self._call(POSTED_EVIDENCE + word(job_key))
        if len(raw) < 128:
            raise SettlementError("postedEvidence returned fewer than four words: is the contract the ladder version?")
        return PostedEvidence(raw[:32], raw[32:64], raw[64:96], raw[96:128])

    def posted_answer(self, job_key: bytes, role: str) -> PostedAnswer | None:
        """Reads the job's `MidAnswerPosted` ("mid") or `TrustedAnswerPosted` ("trusted") event with one
        `eth_getLogs` over the last `log_lookback_blocks` blocks: the answer a provider put on record,
        with its signature, for a relayer that was never given it. The caller must still check it against
        `postedEvidence`, which is the contract's own record; a log is only where the fields are found."""
        topic = MID_ANSWER_POSTED_TOPIC if role == "mid" else TRUSTED_ANSWER_POSTED_TOPIC
        try:
            latest = int(self._rpc("eth_blockNumber", []), 16)
            query = {
                "address": to_hex(self.address), "topics": [to_hex(topic), to_hex(job_key)],
                "fromBlock": hex(max(0, latest - self.log_lookback_blocks)), "toBlock": hex(latest),
            }  # fmt: skip
            logs = self._rpc("eth_getLogs", [query])
        except SettlementError:
            raise
        except Exception as error:
            raise SettlementError(f"could not read the answer-posted event: {error}") from error
        for log in reversed(logs or []):
            try:
                if from_hex(log["address"], 20) == self.address:
                    return decode_answer_posted(log)
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def unsent(self, data: bytes, sender: Address | None = None) -> UnsignedTransaction:
        """Simulates a call to the contract from `sender` and returns it unsigned, with a gas estimate.
        Raises `SettlementError` when it would revert."""
        call = {"from": to_hex(sender or self.sender), "to": to_hex(self.address), "data": to_hex(data)}
        try:
            self._rpc("eth_call", [call, "latest"])
            gas = int(self._rpc("eth_estimateGas", [call]), 16)
        except RpcError as error:
            raise SettlementError(f"the call would revert: {error} {error.data or ''}".strip()) from None
        return UnsignedTransaction(self.chain_id, to_hex(self.address), to_hex(data), gas)

    def post_trusted_answer(
        self, auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes,
        trusted_sig: bytes,
    ) -> UnsignedTransaction:  # fmt: skip
        """Simulates `postTrustedAnswer` and returns it unsigned. Nothing is sent."""
        return self.unsent(post_trusted_answer_calldata(auth, price, commitment_a, commitment_b, answer_hash, trusted_sig))

    def post_mid_answer(
        self, auth: JobAuthorization, price: int, commitment_a: bytes, commitment_b: bytes, answer_hash: bytes,
        mid_sig: bytes,
    ) -> UnsignedTransaction:  # fmt: skip
        """Simulates `postMidAnswer` and returns it unsigned. Nothing is sent."""
        return self.unsent(post_mid_answer_calldata(auth, price, commitment_a, commitment_b, answer_hash, mid_sig))

    def _simulate(self, data: bytes) -> Reason | None:
        """None when the call would succeed, the reason when the contract rejects the job; other
        failures (paused, a node error) are raised."""
        try:
            self._call(data)
        except RpcError as error:
            raw = from_hex(error.data) if error.data and error.data.startswith("0x") else b""
            if raw[:4] == REJECTED_SELECTOR and len(raw) >= 68:
                return Reason(int.from_bytes(raw[36:68], "big"))
            raise
        return None

    def pull_transaction(self, descriptor: ChannelDescriptor, cumulative_amount: int, signature: bytes) -> UnsignedTransaction:
        """Simulates `pull(descriptor, cumulativeAmount, signature)` and returns it unsigned."""
        from eth_abi.abi import encode

        fields = _descriptor_tuple(descriptor)
        data = PULL + encode([DESCRIPTOR_ABI_TYPE, "uint96", "bytes"], [fields, cumulative_amount, signature])
        try:
            self._call(data)
        except RpcError as error:
            raise SettlementError(f"pull would revert: {error}") from None
        call = {"from": to_hex(self.sender), "to": to_hex(self.address), "data": to_hex(data)}
        gas = int(self._rpc("eth_estimateGas", [call]), 16)
        return UnsignedTransaction(self.chain_id, to_hex(self.address), to_hex(data), gas)

    def submit(self, jobs: Sequence[Settlement], strict: bool = False, pulls: Sequence[Voucher] = ()) -> Submission:
        """Simulates each job with `settle`, then all that passed together, estimates the gas, and returns
        one unsigned `pullAndSettleBatch(pulls, jobs, strict)`. Nothing is sent.

        `pulls` are vouchers to redeem in the same transaction; one whose `pull` would revert alone is
        left out. Jobs are simulated against the credit that is on the chain now, so a job that needs
        credit from a voucher in the same batch is reported as InsufficientCredit: send the pull first.
        """
        from eth_abi.abi import encode

        usable = []
        for descriptor, amount, signature in pulls:
            request = (_descriptor_tuple(descriptor), amount, signature)
            try:
                self._call(PULL + encode([DESCRIPTOR_ABI_TYPE, "uint96", "bytes"], list(request)))
            except RpcError:
                continue
            usable.append(request)

        fee_bps, flat_fee = self.fee_bps(), self.flat_fee()
        passing: list[Settlement] = []
        rejected: list[JobRejected] = []
        for job in jobs:
            reason = self._simulate(SETTLE + encode([SETTLEMENT_ABI_TYPE], [job.abi_tuple()]))
            if reason is None:
                passing.append(job)
            elif strict:
                raise SettlementRejected(job.auth.job_key(), reason)
            else:
                rejected.append(JobRejected(job.auth.job_key(), reason))
        if not passing and not usable:
            return Submission((), tuple(rejected), None, final=False)
        types = [f"{PULL_REQUEST_ABI_TYPE}[]", f"{SETTLEMENT_ABI_TYPE}[]", "bool"]
        tuples = [j.abi_tuple() for j in passing]
        data = PULL_AND_SETTLE + encode(types, [usable, tuples, strict])
        # Jobs that pass alone can still fail together (one caller's credit spent twice): simulate the batch
        # strictly, so that such a batch is reported instead of returned.
        together = self._simulate(PULL_AND_SETTLE + encode(types, [usable, tuples, True]))
        if together is not None:
            raise SettlementError(f"the batch fails together although each job passes alone: {together.name}")
        call = {"from": to_hex(self.sender), "to": to_hex(self.address), "data": to_hex(data)}
        gas = int(self._rpc("eth_estimateGas", [call]), 16)
        events = tuple(expected_event(job, fee_bps, flat_fee) for job in passing)
        for event in events:
            self._simulated[event.job_key] = event
        transaction = UnsignedTransaction(self.chain_id, to_hex(self.address), to_hex(data), gas)
        return Submission(events, tuple(rejected), transaction, final=False)


@dataclass
class Balances:
    """Convenience for tests and reports: credit per account for one token."""

    token: Address
    backend: MemorySettlement
    names: dict[Address, str] = field(default_factory=dict)

    def snapshot(self) -> dict[str, int]:
        return {name: self.backend.credit_of(self.token, address) for address, name in self.names.items()}


__all__ = [
    "ALLOWED_CHAIN_IDS",
    "Balances",
    "ChainSettlement",
    "ChannelDescriptor",
    "MemorySettlement",
    "Outcome",
    "PostedEvidence",
    "RpcError",
    "SettlementBackend",
    "SettlementError",
    "SettlementRejected",
    "Submission",
    "UnsignedTransaction",
    "http_rpc",
    "post_mid_answer_calldata",
    "post_reveal_calldata",
    "post_trusted_answer_calldata",
    "voucher_digest",
]
