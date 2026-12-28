from dataclasses import replace
from fractions import Fraction
from itertools import permutations

import pytest

from vw_client.agent_auction import Endpoint, Offer, Repeat, Scope, Turn, choose

scope = Scope("acct", "run", "studio-1")
a = Endpoint("X", "a", "model-1")
b = Endpoint("Y", "b", "model-2")
turn = Turn(scope, 100, 1000, 3000, 30000, 30000, 10000, 42)
cheap = Offer(a, "qa", scope.policy, 999, 300, 200, 500, 8000, 5000, 900, True, True)
good = Offer(b, "qb", scope.policy, 999, 420, 200, 650, 9000, 8000, 950, True, True)
warm = Repeat(scope, a, "renewed", 999, 150, 400)


def test_effective_cost() -> None:
    d = choose(turn, [cheap, good])
    assert d.reason == "ranked" and d.operators == 2
    assert d.choice and d.choice.endpoint == b and d.choice.per_usable == 775
    assert d.choice.reserve == 650 and d.choice.cost == 620
    assert choose(turn, [cheap]).reason == "single_source"
    assert choose(turn, [cheap, replace(good, endpoint=replace(b, operator="X"))]).operators == 1


def test_bid_stays_flat_without_confirmed_repeat() -> None:
    for prior in (None, a, replace(a, revision="new")):
        d = choose(replace(turn, prior=prior), [cheap, good])
        assert d.choice and d.choice.endpoint == b
    d = choose(replace(turn, prior=a), [replace(cheap, repeat=warm), good])
    assert d.choice and d.choice.quote_id == "renewed" and d.choice.reserve == 500
    assert d.choice.per_usable == 700 and d.choice.move == "stay"


@pytest.mark.parametrize(
    "repeat",
    [
        replace(warm, scope=replace(scope, account="other")),
        replace(warm, scope=replace(scope, run="other")),
        replace(warm, scope=replace(scope, policy="other")),
        replace(warm, endpoint=b),
        replace(warm, endpoint=replace(a, revision="old")),
        replace(warm, valid_until_ms=100),
        replace(warm, price=500),
        replace(warm, quote_id=""),
    ],
)
def test_stale_or_foreign_reuse(repeat: Repeat) -> None:
    d = choose(replace(turn, prior=a), [replace(cheap, repeat=repeat)])
    assert d.choice and d.choice.delivery_bid == cheap.bid and d.choice.p95_ms == 900


def test_transfer_changes_choice() -> None:
    d = choose(replace(turn, prior=a, handoff_cost=200), [cheap, good])
    assert d.choice and d.choice.endpoint == a
    d = choose(replace(turn, prior=a, handoff_ms=51), [cheap, good])
    assert d.choice and d.choice.endpoint == a and ("b", "deadline") in d.rejected
    d = choose(replace(turn, prior=a, handoff_cost=100), [replace(cheap, eligible=False), good])
    assert d.choice and d.choice.move == "switch" and d.choice.cost == 720 and d.choice.reserve == 750
    assert d.choice.per_usable == 900


def test_no_cold_credit_from_discount() -> None:
    d = choose(replace(turn, prior=a, supplier_room=499), [replace(cheap, repeat=warm)])
    assert d.choice is None and d.rejected == (("a", "cold_budget"),)
    assert choose(replace(turn, prior=a, supplier_room=749, handoff_cost=100), [good]).choice is None


@pytest.mark.parametrize(
    ("q", "reason"),
    [
        (replace(cheap, eligible=False), "ineligible"),
        (replace(cheap, quality_ok=False), "missing_evidence"),
        (replace(cheap, policy="other"), "ineligible"),
        (replace(cheap, valid_until_ms=100), "invalid_quote"),
        (replace(cheap, bid=0), "invalid_quote"),
        (replace(cheap, billed_floor_bps=None), "missing_evidence"),
        (replace(cheap, p95_ms=None), "missing_evidence"),
        (replace(cheap, usable_floor_bps=9000), "invalid_evidence"),
        (replace(cheap, usable_floor_bps=0), "invalid_evidence"),
        (replace(cheap, cold_max=499), "cold_budget"),
        (replace(cheap, usable_floor_bps=None), "missing_evidence"),
    ],
)
def test_filter(q: Offer, reason: str) -> None:
    d = choose(turn, [q])
    assert d.choice is None and d.reason == "no_offer" and d.rejected == (("a", reason),)


def test_tie_replay() -> None:
    offers = [cheap, replace(cheap, endpoint=b, quote_id="qb")]
    assert len({choose(turn, list(o)) for o in permutations(offers)}) == 1
    d = choose(replace(turn, prior=a), offers)
    assert d.choice and d.choice.endpoint == a
    d = choose(turn, [cheap, replace(cheap, endpoint=b, p95_ms=800)])
    assert d.choice and d.choice.endpoint == b
    with pytest.raises(ValueError):
        choose(turn, [cheap, cheap])


def test_no_fallback_on_pending_work_or_exhaustion() -> None:
    assert choose(replace(turn, unresolved=True), [cheap, good]).reason == "reconcile"
    assert choose(replace(turn, run_room=2999), [cheap]).reason == "buyer_budget"
    assert choose(replace(turn, account_room=2999), [cheap]).reason == "buyer_budget"
    assert choose(replace(turn, run_room=3000, account_room=3000), [cheap]).choice
    assert choose(turn, []).reason == "no_offer"


def test_full_cost_limit_with_fractional_units() -> None:
    q = replace(cheap, bid=700, cold_max=900, billed_floor_bps=7500)
    d = choose(turn, [q])
    assert d.choice and d.choice.per_usable == Fraction(900 * 10000, 5000)
    assert choose(turn, [replace(q, billed_floor_bps=7499)]).rejected == (("a", "margin"),)
    assert choose(replace(turn, retail=2999), [q]).choice is None
    with pytest.raises(ValueError):
        choose(turn, [replace(q, bid=-1)])
    with pytest.raises(ValueError):
        replace(turn, margin_bps=10001)
