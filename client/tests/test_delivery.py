from dataclasses import replace

import pytest

from vw_client.agent_auction import Endpoint, Offer, Scope, Turn
from vw_client.delivery import Bid, Escrow, Request, select
from vw_client.settlement import to_hex
from vw_client.signers import LocalSigner

contract = Escrow(31337, b"e" * 20)
request = Request(b"r" * 32, b"j" * 32, b"s" * 32, 110)
scope = Scope("wallet", to_hex(request.run), "answer-rules")
turn = Turn(scope, 100000, 5000, 3000, 30000, 30000, 10000, 42)


def offer(index: int, price: int, usable: int) -> tuple[Bid, bytes]:
    signer = LocalSigner(bytes([index]) * 32)
    q = Offer(
        Endpoint(str(index), to_hex(signer.address), "v1"),
        str(index),
        scope.policy,
        105000,
        price,
        200,
        800,
        9000,
        usable,
        750,
        True,
        True,
    )
    b = Bid(request, q)
    return b, signer.sign_digest(b.digest(contract))


first = offer(1, 300, 5000)
second = offer(2, 420, 8000)


def test_signed_delivery_selection() -> None:
    result = select(contract, request, turn, [first, second], finality_ms=500)
    assert result.choice and result.choice.delivery_bid == 420
    assert select(contract, request, turn, [first], finality_ms=500).choice is None
    assert select(contract, request, turn, [first, second], finality_ms=5000).choice is None
    assert select(contract, request, replace(turn, deadline_ms=1000), [first, second], finality_ms=500).choice is None
    q, s = second
    missing = replace(q, offer=replace(q.offer, quality_ok=False))
    assert select(contract, request, turn, [first, (missing, s)], finality_ms=500).choice is None


def test_scope_and_price_binding() -> None:
    q, s = second
    for b in [
        replace(q, offer=replace(q.offer, bid=200)),
        replace(q, offer=replace(q.offer, policy="other")),
        replace(q, offer=replace(q.offer, endpoint=replace(q.offer.endpoint, revision="next"))),
        replace(q, request=replace(request, deliver_by=120)),
    ]:
        with pytest.raises(ValueError):
            select(contract, request, turn, [first, (b, s)], finality_ms=500)
    for target in [replace(contract, chain_id=4217), replace(contract, address=b"a" * 20)]:
        with pytest.raises(ValueError):
            select(target, request, turn, [first, second], finality_ms=500)
