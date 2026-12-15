from __future__ import annotations

import random
from fractions import Fraction

import pytest

from vw_auditor.power import (
    bond_table,
    min_bond,
    p_dispute,
    p_dispute_exact,
    power_table,
    worst_case_bond,
    wrong_count,
)


def monte_carlo(batch: int, n: int, tau_bps: int, wrong: int, trials: int, seed: int) -> float:
    rng = random.Random(seed)
    limit = tau_bps * n // 10_000
    population = range(batch)  # receipts 0..wrong-1 are the wrong ones
    hits = sum(sum(i < wrong for i in rng.sample(population, n)) > limit for _ in range(trials))
    return hits / trials


@pytest.mark.parametrize(("batch", "n", "x_bps"), [(100, 20, 1000), (1000, 40, 500)])
def test_exact_power_agrees_with_monte_carlo(batch: int, n: int, x_bps: int) -> None:
    exact = p_dispute(batch, n, 500, x_bps)
    simulated = monte_carlo(batch, n, 500, wrong_count(batch, x_bps), trials=40_000, seed=1)
    assert 0.05 < exact < 0.95
    assert abs(exact - simulated) < 0.01  # one sd is at most 0.0025


def test_wrong_count_rounds_up() -> None:
    assert [wrong_count(100, x) for x in (0, 20, 500, 10_000)] == [0, 1, 5, 100]
    assert wrong_count(1000, 20) == 2


def test_closed_form_cases() -> None:
    assert p_dispute_exact(100, 20, 500, 0) == 0
    assert p_dispute_exact(100, 20, 500, 1) == 0  # one wrong can never exceed t = 1
    assert p_dispute_exact(100, 20, 500, 100) == 1
    assert p_dispute_exact(100, 10, 500, 1) == Fraction(1, 10)  # t = 0: caught iff sampled
    assert p_dispute_exact(4, 20, 500, 4) == 0  # sample under 5 never disputes
    assert p_dispute_exact(10, 20, 500, 1) == 1  # whole batch sampled, t = 0


def test_power_is_monotone_in_wrong_share() -> None:
    values = [p_dispute_exact(100, 20, 500, w) for w in range(101)]
    assert values == sorted(values)


def test_min_bond_makes_cheating_break_even() -> None:
    p = p_dispute_exact(100, 20, 500, 10)
    bond = min_bond(1_000_000, 100, 1000, p)
    assert bond is not None
    gain = 10 * 1_000_000
    assert p * bond >= gain > p * (bond - 1)
    assert min_bond(1_000_000, 100, 1000, 0.5) == 20_000_000
    assert min_bond(1_000_000, 100, 20, Fraction(0)) is None
    assert min_bond(1_000_000, 100, 0, Fraction(0)) == 0


def test_worst_case_bond_covers_every_violating_share() -> None:
    price, batch, n = 1_000_000, 100, 20
    worst, at = worst_case_bond(price, batch, n, 500)
    for wrong in range(6, batch + 1):
        assert p_dispute_exact(batch, n, 500, wrong) * worst >= wrong * price
    assert (worst, at) == (batch * price, batch)


def test_tables_render() -> None:
    assert len(power_table().splitlines()) == 10
    assert power_table().splitlines()[-1].split()[:3] == ['1000', '40', '2']
    assert "worst" in bond_table(1_000_000)
