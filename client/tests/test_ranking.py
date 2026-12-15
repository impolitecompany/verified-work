from __future__ import annotations

import random
from collections import Counter
from fractions import Fraction

import pytest
from conftest import CLASS, SPEC, A, B, C, D

from vw_client.model import ProviderRecord, all_in, half_fee
from vw_client.ranking import NotEnoughProviders, eligible, pass_rate, pick_pair, rank, score, select_pair


def rec(address: bytes, jobs: int = 0, passes: int = 0, price: int = 10, cls: bytes = CLASS) -> ProviderRecord:
    return ProviderRecord(address, cls, jobs, passes, price)


def test_score_formula() -> None:
    record = rec(A, jobs=8, passes=6, price=30)
    assert pass_rate(record) == Fraction(7, 10)
    assert score(record, 100) == Fraction(49)
    assert pass_rate(rec(B)) == Fraction(1, 2)  # no history: (0 + 1) / (0 + 2)


def test_score_uses_the_callers_all_in_cost() -> None:
    assert half_fee(10_000, 250) == 125 and all_in(10_000, 250) == 10_125
    assert half_fee(79, 250) == 0  # floor: tiny prices carry no fee
    record = rec(A, jobs=8, passes=6, price=10_000)
    assert score(record, 20_000, fee_bps=250) == Fraction(7, 10) * (20_000 - 10_125)
    assert score(record, 20_000, fee_bps=2_000) == Fraction(7, 10) * (20_000 - 11_000)


def test_eligibility() -> None:
    records = [
        rec(A, price=99),
        rec(B, price=100),  # cost == budget: score 0, not eligible
        rec(C, price=101),  # cost above budget
        rec(D, price=10, cls=SPEC),  # other task class
    ]
    assert [r.address for r in eligible(records, CLASS, 100)] == [A]
    assert eligible(records, CLASS, 100, exclude=(A,)) == []


def test_eligibility_counts_the_fee_half() -> None:
    records = [rec(A, price=9_000), rec(B, price=9_100)]  # all-in at 2000 bps: 9900 and 10010
    assert [r.address for r in eligible(records, CLASS, 10_000, fee_bps=2_000)] == [A]
    assert len(eligible(records, CLASS, 10_000, fee_bps=0)) == 2


def test_no_eligible_provider() -> None:
    rng = random.Random(0)
    assert rank([], CLASS, 100, rng) == []
    with pytest.raises(NotEnoughProviders):
        select_pair([], CLASS, 100, rng)
    with pytest.raises(NotEnoughProviders):
        select_pair([rec(A, price=500), rec(B, price=500)], CLASS, 100, rng)


def test_fewer_than_two_eligible() -> None:
    with pytest.raises(NotEnoughProviders):
        select_pair([rec(A, price=10), rec(B, price=1_000)], CLASS, 100, random.Random(0))


def test_exactly_two_eligible_always_paired() -> None:
    for seed in range(20):
        pair = select_pair([rec(A), rec(B), rec(C, price=1_000)], CLASS, 100, random.Random(seed))
        assert {p.address for p in pair} == {A, B}


def test_top_three_by_score_best_first() -> None:
    records = [
        rec(A, jobs=10, passes=10, price=10),  # 11/12 * 90
        rec(B, jobs=10, passes=0, price=10),  # 1/12 * 90: worst
        rec(C, jobs=10, passes=9, price=10),  # 10/12 * 90
        rec(D, jobs=10, passes=10, price=50),  # 11/12 * 50
    ]
    for seed in range(20):
        assert [r.address for r in rank(records, CLASS, 100, random.Random(seed))] == [A, C, D]
        assert [r.address for r in rank(records[::-1], CLASS, 100, random.Random(seed))] == [A, C, D]


def test_ties_at_the_cutoff_are_broken_at_random() -> None:
    """One clear leader and three tied for the two remaining seats: each tied provider gets 2/3."""
    leader = rec(A, jobs=10, passes=10)
    tied = [rec(bytes([n]) * 20) for n in (1, 2, 3)]
    seats: Counter[bytes] = Counter()
    trials = 3_000
    for seed in range(trials):
        top = rank([leader, *tied], CLASS, 100, random.Random(seed))
        assert top[0] == leader and len(top) == 3
        seats.update(r.address for r in top[1:])
    for record in tied:
        assert abs(seats[record.address] / trials - 2 / 3) < 0.04


def test_rank_is_independent_of_input_order() -> None:
    records = [rec(bytes([n]) * 20) for n in range(1, 7)]
    for seed in range(10):
        assert rank(records, CLASS, 100, random.Random(seed)) == rank(records[::-1], CLASS, 100, random.Random(seed))


def test_pairing_is_uniform_over_top_three() -> None:
    records = [rec(A, 10, 10), rec(B, 10, 9), rec(C, 10, 8), rec(D, 10, 0)]
    counts: Counter[frozenset[bytes]] = Counter()
    trials = 6_000
    for seed in range(trials):
        first, second = select_pair(records, CLASS, 100, random.Random(seed), fee_bps=250)
        counts[frozenset((first.address, second.address))] += 1
    assert set(counts) == {frozenset((A, B)), frozenset((A, C)), frozenset((B, C))}
    for count in counts.values():
        assert abs(count / trials - 1 / 3) < 0.03


def test_cost_cap_restricts_pairs() -> None:
    top = [rec(A, price=10), rec(B, price=20), rec(C, price=60)]
    for seed in range(30):
        pair = pick_pair(top, random.Random(seed), max_total_cost=35)
        assert {p.address for p in pair} == {A, B}
    with pytest.raises(NotEnoughProviders):
        pick_pair(top, random.Random(0), max_total_cost=29)


def test_cost_cap_uses_all_in_costs() -> None:
    top = [rec(A, price=10_000), rec(B, price=10_000)]
    assert pick_pair(top, random.Random(0), max_total_cost=20_000, fee_bps=0)
    with pytest.raises(NotEnoughProviders):  # 2 * 10_125 = 20_250 at 250 bps
        pick_pair(top, random.Random(0), max_total_cost=20_249, fee_bps=250)
    assert pick_pair(top, random.Random(0), max_total_cost=20_250, fee_bps=250)
