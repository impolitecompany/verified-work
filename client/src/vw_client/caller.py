"""The caller side of the market: what to sign, and how to check what was settled.

This SDK opens nothing on-chain and sends no transaction. It produces the EIP-712 documents a
wallet signs (one JobAuthorization per request, a channel voucher to fund them), signs them when given a
key, and verifies that the settlement recorded for a job is the one the caller authorized.

    account = CallerAccount(LocalSigner(key), Domain(chain_id, settlement_address))
    request = account.sign_request(prompt, task_class, now)        # proves the caller is the one asking
    proposal = market.propose(prompt, task_class, budget, request) # the relayer picks the pair and the rungs
    auth = proposal.authorization                                   # one job per request
    account.check(auth, prompt=prompt, budget=budget, ...)          # never sign what was not asked for
    receipt = market.answer(proposal, account.sign(auth))
    verify_settlement(auth, event)                                  # against the JobSettled event

Funding is a TIP-1034 channel whose payee is the settlement contract; opening it and calling `lock`
are transactions the caller sends with its own wallet. `voucher_typed_data` is what the caller signs
to let the relayer pull from that channel.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .canonical import answer_hash, keccak256, task_class_id
from .model import Address
from .provider_protocol import JobRequest
from .settlement import (
    FLAG_MATCHED_A,
    FLAG_MATCHED_B,
    FLAG_MID_MATCHED,
    ZERO32,
    Domain,
    JobAuthorization,
    JobSettled,
    Outcome,
    Signer,
    authorization_typed_data,
    from_hex,
    to_hex,
    word,
)
from .settlement_backend import RESERVE_ADDRESS, ChannelDescriptor, voucher_digest

JOB_SETTLED_TOPIC = keccak256(
    b"JobSettled(bytes32,address,address,address,address,address,address,bytes32,bytes32,bytes32,uint256,uint256,uint256)"
)
_AMOUNT_MASK = (1 << 60) - 1


def pack_result(event: JobSettled) -> int:
    """The `result` word of a `JobSettled` event, as the contract packs it. The amount paid to the mid
    provider is not in the word: it is the event's own `paidMid` field."""
    return (
        int(event.outcome) | event.flags << 8 | event.paid_a << 16 | event.paid_b << 76
        | event.paid_trusted << 136 | event.fee << 196
    )  # fmt: skip


def unpack_result(result: int) -> tuple[Outcome, int, int, int, int, int]:
    """outcome, flags, paidA, paidB, paidTrusted, fee: the contract's `decodeResult`."""
    return (
        Outcome(result & 0xFF), result >> 8 & 0xFF, result >> 16 & _AMOUNT_MASK, result >> 76 & _AMOUNT_MASK,
        result >> 136 & _AMOUNT_MASK, result >> 196,
    )  # fmt: skip


class CallerError(Exception):
    """An authorization or a settlement is not what the caller asked for."""


def voucher_typed_data(descriptor: ChannelDescriptor, cumulative_amount: int, chain_id: int) -> dict[str, Any]:
    """The EIP-712 document for a cumulative channel voucher (TIP-1034)."""
    return {
        "types": {
            "EIP712Domain": [
                {"type": "string", "name": "name"},
                {"type": "string", "name": "version"},
                {"type": "uint256", "name": "chainId"},
                {"type": "address", "name": "verifyingContract"},
            ],
            "Voucher": [{"type": "bytes32", "name": "channelId"}, {"type": "uint96", "name": "cumulativeAmount"}],
        },
        "primaryType": "Voucher",
        "domain": {
            "name": "TIP20 Channel Reserve",
            "version": "1",
            "chainId": chain_id,
            "verifyingContract": to_hex(RESERVE_ADDRESS),
        },
        "message": {"channelId": to_hex(descriptor.channel_id(chain_id)), "cumulativeAmount": cumulative_amount},
    }


@dataclass(frozen=True)
class CallerAccount:
    signer: Signer
    domain: Domain

    @property
    def address(self) -> Address:
        return self.signer.address

    def typed_data(self, auth: JobAuthorization) -> dict[str, Any]:
        return authorization_typed_data(self.domain, auth)

    def sign(self, auth: JobAuthorization) -> bytes:
        if auth.caller != self.address:
            raise CallerError("the authorization names another caller")
        return self.signer.sign_digest(self.domain.digest(auth.job_key()))

    def request_typed_data(self, prompt: str, task_class: str, issued_at: int) -> dict[str, Any]:
        """The EIP-712 document of the proposal request, for a wallet that holds the key."""
        return JobRequest.of(self.address, prompt, task_class, issued_at).typed_data(self.domain)

    def sign_request(self, prompt: str, task_class: str, issued_at: int) -> dict[str, str]:
        """The `request` object of `POST /v1/jobs`: a signature by the caller key over this prompt, this task
        class and the current time. A relayer asks providers to work on an unsigned proposal only with it.
        Each one is good for one proposal, and only for a few minutes around `issued_at` (Unix seconds)."""
        digest = JobRequest.of(self.address, prompt, task_class, issued_at).digest(self.domain)
        return {"issued_at": str(issued_at), "signature": to_hex(self.signer.sign_digest(digest))}

    def sign_voucher(self, descriptor: ChannelDescriptor, cumulative_amount: int) -> bytes:
        if descriptor.signer != self.address:
            raise CallerError("the channel's vouchers are signed by another key")
        if descriptor.payee != self.domain.verifying_contract:
            raise CallerError("the channel does not pay the settlement contract")
        return self.signer.sign_digest(voucher_digest(descriptor.channel_id(self.domain.chain_id), cumulative_amount, self.domain.chain_id))

    def check(
        self,
        auth: JobAuthorization,
        *,
        prompt: str,
        task_class: str,
        token: Address,
        budget: int,
        max_fee_bps: int,
        latest_expiry: int,
        max_flat_fee: int = 0,
        used_nonces: Sequence[int] = (),
    ) -> None:
        """Raises unless `auth` is a job this caller asked for, within what it allowed. A relayer
        proposes authorizations; this is what stands between a proposal and a signature."""
        problems = []
        if auth.caller != self.address:
            problems.append("names another caller")
        if auth.token != token:
            problems.append("spends another token")
        if auth.spec_hash != keccak256(prompt.encode("utf-8")):
            problems.append("is for another prompt")
        if auth.task_class != task_class_id(task_class):
            problems.append("is for another task class")
        if auth.budget > budget:
            problems.append("has a larger budget")
        if auth.max_fee_bps > max_fee_bps:
            problems.append("allows a larger fee")
        if auth.max_flat_fee > max_flat_fee:
            problems.append("allows a larger flat fee")
        if auth.expiry > latest_expiry or auth.reveal_deadline >= auth.expiry:
            problems.append("stays valid too long")
        if auth.nonce in used_nonces:
            problems.append("reuses a nonce")
        parties = [auth.caller, auth.provider_a, auth.provider_b, auth.trusted_provider]
        if auth.has_mid:
            parties.append(auth.mid_provider)
        elif auth.max_price_mid:
            problems.append("prices a mid provider it does not name")
        if len(set(parties)) != len(parties):
            problems.append("does not name distinct parties")
        if problems:
            raise CallerError("the proposed authorization " + ", ".join(problems))


def verify_settlement(auth: JobAuthorization, event: JobSettled, *, answer: str | None = None) -> None:
    """Raises unless `event` is the settlement of `auth` and is within what `auth` allowed.

    With `answer`, also checks that the text the caller was given is the answer that was settled.
    The event must come from the settlement contract itself (see `find_settlement`); this function
    checks its content, not where it came from.
    """
    if event.job_key != auth.job_key():
        raise CallerError("the event is for another job")
    expected = (
        auth.caller, auth.token, auth.provider_a, auth.provider_b, auth.mid_provider, auth.trusted_provider,
        auth.task_class, auth.spec_hash,
    )  # fmt: skip
    found = (
        event.caller, event.token, event.provider_a, event.provider_b, event.mid_provider, event.trusted_provider,
        event.task_class, event.spec_hash,
    )  # fmt: skip
    if expected != found:
        raise CallerError("the event does not match the authorization")
    if event.charged > auth.budget:
        raise CallerError("the job was charged more than its budget")
    if event.flat_fee > auth.max_flat_fee or event.flat_fee > event.fee:
        raise CallerError("the job was charged a larger flat fee than its authorization allows")
    if event.outcome is Outcome.UNRESOLVED and event.flat_fee:
        raise CallerError("an unresolved job must cost nothing")
    if event.outcome is Outcome.UNRESOLVED and (event.charged or event.final_hash != ZERO32):
        raise CallerError("an unresolved job must cost nothing")
    if event.outcome is Outcome.AGREED and event.flags & (FLAG_MATCHED_A | FLAG_MATCHED_B) != (FLAG_MATCHED_A | FLAG_MATCHED_B):
        raise CallerError("an agreed job must have two matching answers")
    if event.outcome is Outcome.MID_DECIDED:
        low_cost_matched = event.flags & (FLAG_MATCHED_A | FLAG_MATCHED_B)
        if not auth.has_mid or event.flags & FLAG_MID_MATCHED == 0 or not low_cost_matched:
            raise CallerError("a job decided by the mid provider needs its answer and an equal low-cost answer")
    if event.paid_mid and (not auth.has_mid or event.flags & FLAG_MID_MATCHED == 0):
        raise CallerError("a mid provider was paid without a matching mid answer")
    if answer is not None and answer_hash(answer) != event.final_hash:
        raise CallerError("the answer given is not the answer that was settled")


def decode_job_settled(log: Mapping[str, Any]) -> JobSettled:
    """A `JobSettled` event from a JSON-RPC log object."""
    topics = [from_hex(topic, 32) for topic in log["topics"]]
    if len(topics) != 3 or topics[0] != JOB_SETTLED_TOPIC:
        raise CallerError("not a JobSettled log")
    data = from_hex(log["data"])
    if len(data) != 11 * 32:
        raise CallerError("unexpected JobSettled data length")
    words = [data[i : i + 32] for i in range(0, len(data), 32)]

    try:
        outcome, flags, paid_a, paid_b, paid_trusted, fee = unpack_result(int.from_bytes(words[8], "big"))
    except ValueError:
        raise CallerError("unknown outcome in a JobSettled log") from None
    return JobSettled(
        job_key=topics[1], caller=topics[2][12:], token=words[0][12:], provider_a=words[1][12:],
        provider_b=words[2][12:], mid_provider=words[3][12:], trusted_provider=words[4][12:], task_class=words[5],
        spec_hash=words[6], final_hash=words[7], outcome=outcome, flags=flags, paid_a=paid_a, paid_b=paid_b,
        paid_mid=int.from_bytes(words[9], "big"), paid_trusted=paid_trusted, fee=fee,
        flat_fee=int.from_bytes(words[10], "big"),
    )  # fmt: skip


def encode_job_settled(event: JobSettled, address: Address) -> dict[str, Any]:
    """The log object `decode_job_settled` reads; for tests and for backends that keep events."""
    values = (
        event.token, event.provider_a, event.provider_b, event.mid_provider, event.trusted_provider, event.task_class,
        event.spec_hash, event.final_hash, pack_result(event), event.paid_mid, event.flat_fee,
    )  # fmt: skip
    return {
        "address": to_hex(address),
        "topics": [to_hex(JOB_SETTLED_TOPIC), to_hex(event.job_key), to_hex(word(event.caller))],
        "data": to_hex(b"".join(word(value) for value in values)),
    }


# How far before a settling transaction's block a job's `JobSettled` event is looked for: under the 100,000-block
# range public nodes allow, and longer than a job lives, so a job settled by an earlier send is still found.
SETTLEMENT_LOOKBACK_BLOCKS = 99_000


def find_settlement(
    rpc: Any, settlement: Address, auth: JobAuthorization, from_block: int | str = 0, to_block: int | str = "latest",
) -> JobSettled | None:
    """Reads the chain (one `eth_getLogs`) for the job's `JobSettled` event, emitted by `settlement`
    and nobody else, and verifies it against the authorization. None while the job is not settled.
    Public nodes refuse a range wider than about 100,000 blocks (Tempo's does), so callers on a long chain pass
    a bounded `from_block` and `to_block` (see `SETTLEMENT_LOOKBACK_BLOCKS`)."""
    logs = rpc(
        "eth_getLogs",
        [
            {
                "address": to_hex(settlement),
                "topics": [to_hex(JOB_SETTLED_TOPIC), to_hex(auth.job_key())],
                "fromBlock": hex(from_block) if isinstance(from_block, int) else from_block,
                "toBlock": hex(to_block) if isinstance(to_block, int) else to_block,
            }
        ],
    )
    for log in logs:
        if from_hex(log["address"], 20) != settlement:
            continue
        event = decode_job_settled(log)
        verify_settlement(auth, event)
        return event
    return None
