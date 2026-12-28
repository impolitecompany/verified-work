"""Single-generator delivery bids. No network, signing or custody.

The operator supplies the approved deployment, independent evidence and permission
checks. Provider signatures cover commercial terms. They cannot attest quality.
One signed bid per endpoint and job. Repeat prices require fresh signed bids.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

from .agent_auction import Decision, Offer, Turn, choose
from .canonical import keccak256
from .settlement import DOMAIN_TYPEHASH, from_hex, to_hex, valid_signature, word

BID = keccak256(
    b"Bid(bytes32 job,bytes32 run,bytes32 terms,address provider,uint128 price,uint64 acceptBy,uint64 deliverBy)"
)
DELIVERY = keccak256(b"Delivery(bytes32 bidDigest,bytes32 result)")
APPROVAL = keccak256(b"Approval(bytes32 deliveryDigest)")


def _check(value: bytes, length: int) -> bytes:
    if not isinstance(value, bytes) or len(value) != length or not any(value):
        raise ValueError("invalid or empty field")
    return value


@dataclass(frozen=True)
class Escrow:
    chain_id: int
    address: bytes

    def digest(self, payload: bytes) -> bytes:
        if type(self.chain_id) is not int or self.chain_id <= 0:
            raise ValueError("invalid chain")
        domain = keccak256(
            DOMAIN_TYPEHASH
            + keccak256(b"ImpoliteDelivery")
            + keccak256(b"1")
            + word(self.chain_id)
            + word(_check(self.address, 20))
        )
        return keccak256(b"\x19\x01" + domain + keccak256(payload))

    def delivery(self, bid: bytes, result: bytes) -> bytes:
        return self.digest(DELIVERY + _check(bid, 32) + _check(result, 32))

    def approval(self, delivery: bytes) -> bytes:
        return self.digest(APPROVAL + _check(delivery, 32))


@dataclass(frozen=True)
class Request:
    run: bytes
    job: bytes
    spec: bytes  # randomized commitment to the frozen job and policy, never a raw prompt
    deliver_by: int  # Unix seconds

    def terms(self, offer: Offer) -> bytes:
        # Canonical JSON list. Only the digest goes on chain.
        fields = [
            "impolite.delivery.1",
            to_hex(_check(self.spec, 32)),
            offer.policy,
            offer.quote_id,
            offer.endpoint.operator,
            offer.endpoint.revision,
        ]
        if not all(isinstance(v, str) and v.strip() for v in fields):
            raise ValueError("missing terms")
        return keccak256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode())


@dataclass(frozen=True)
class Bid:
    request: Request
    offer: Offer  # enrich locally with independently measured costs, quality and eligibility

    def fields(self) -> tuple[bytes, bytes, bytes, bytes, int, int, int]:
        r, q = self.request, self.offer
        address = _check(from_hex(q.endpoint.provider, 20), 20)
        if to_hex(address) != q.endpoint.provider or q.repeat is not None:
            raise ValueError("use a canonical address and a single signed price")
        if type(q.bid) is not int or not 0 < q.bid < 2**128:
            raise ValueError("invalid price")
        if (
            type(q.valid_until_ms) is not int
            or type(r.deliver_by) is not int
            or q.valid_until_ms % 1000
            or not 0 < q.valid_until_ms // 1000 < r.deliver_by < 2**64
        ):
            raise ValueError("invalid deadline")
        return (
            _check(r.job, 32),
            _check(r.run, 32),
            r.terms(q),
            address,
            q.bid,
            q.valid_until_ms // 1000,
            r.deliver_by,
        )

    def digest(self, escrow: Escrow) -> bytes:
        return escrow.digest(BID + b"".join(word(v) for v in self.fields()))


def select(
    escrow: Escrow, request: Request, turn: Turn, offers: list[tuple[Bid, bytes]], *, finality_ms: int
) -> Decision:
    """Validate already normalized offers. Return no dispatchable choice without competition.

    Time allowance includes reservation finality and delivery inclusion. Recheck
    finality and remaining time before dispatch. Do not pass supplier-reported
    evidence, permissions, operator identities or latency as trusted inputs.
    """
    if type(finality_ms) is not int or finality_ms <= 0 or to_hex(request.run) != turn.scope.run:
        raise ValueError("invalid run or finality allowance")
    eligible = []
    for bid, signature in offers:
        q = bid.offer
        if (
            bid.request != request
            or len(signature) != 65
            or not valid_signature(bid.fields()[3], bid.digest(escrow), signature)
        ):
            raise ValueError("unverified offer")
        if (
            turn.now_ms + finality_ms >= q.valid_until_ms
            or turn.now_ms
            + finality_ms
            + (q.p95_ms or 0)
            + (turn.handoff_ms if turn.prior and turn.prior != q.endpoint else 0)
            >= request.deliver_by * 1000
        ):
            continue
        eligible.append(q)
    if turn.deadline_ms <= finality_ms:
        return Decision(None, "deadline", 0)
    decision = choose(replace(turn, deadline_ms=turn.deadline_ms - finality_ms), eligible)
    return decision if decision.reason == "ranked" else replace(decision, choice=None)
