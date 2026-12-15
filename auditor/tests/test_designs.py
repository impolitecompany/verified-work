from __future__ import annotations

import random
from fractions import Fraction

import pytest

from vw_auditor.audit import TwoStage
from vw_auditor.designs import (
    TARGET_RULES,
    design_table,
    meets_targets,
    min_sample_size,
    single_stage,
    two_stage,
    two_stage_table,
)
from vw_auditor.power import p_dispute_exact


def simulate(batch: int, rule: TwoStage, tau_bps: int, wrong: int, trials: int) -> tuple[float, float]:
    rng = random.Random(7)
    limit = tau_bps * (rule.n1 + rule.n2) // 10_000
    disputes = reruns = 0
    for _ in range(trials):
        drawn = rng.sample(range(batch), rule.n1 + rule.n2)  # indices below `wrong` are wrong
        k1 = sum(i < wrong for i in drawn[: rule.n1])
        if k1 <= rule.accept_max:
            reruns += rule.n1
        elif k1 > rule.dispute_above:
            reruns += rule.n1
            disputes += 1
        else:
            reruns += rule.n1 + rule.n2
            disputes += sum(i < wrong for i in drawn) > limit
    return disputes / trials, reruns / trials


@pytest.mark.parametrize(
    ("rule", "tau_bps", "wrong"),
    [(TwoStage(20, 40, 0, 3), 500, 100), (TwoStage(20, 80, 1, 10), 1000, 150)],
)
def test_two_stage_agrees_with_monte_carlo(rule: TwoStage, tau_bps: int, wrong: int) -> None:
    dispute, cost = two_stage(1000, rule, tau_bps, wrong)
    sim_dispute, sim_cost = simulate(1000, rule, tau_bps, wrong, trials=30_000)
    assert 0.05 < dispute < 0.95
    assert abs(float(dispute) - sim_dispute) < 0.012
    assert abs(float(cost) - sim_cost) < 0.6


@pytest.mark.parametrize("wrong", [0, 5, 25, 50, 100, 400])
def test_two_stage_reduces_to_single_stage(wrong: int) -> None:
    # Never accept early, dispute early only when certain: identical to one sample of 60.
    dispute, _ = two_stage(1000, TwoStage(20, 40, -1, 3), 500, wrong)
    assert dispute == p_dispute_exact(1000, 60, 500, wrong)
    # Never continue: identical to one sample of 20 with the SPEC threshold of 1.
    dispute, cost = two_stage(1000, TwoStage(20, 40, 1, 1), 500, wrong)
    assert dispute == p_dispute_exact(1000, 20, 500, wrong) and cost == 20


def test_two_stage_never_disputes_more_than_the_full_sample() -> None:
    rule = TwoStage.for_tolerance(500)
    for wrong in range(0, 300, 7):
        dispute, cost = two_stage(1000, rule, 500, wrong)
        assert dispute <= p_dispute_exact(1000, 60, 500, wrong)
        assert 20 <= cost <= 60


def test_no_requested_single_stage_pair_meets_both_targets() -> None:
    for tau_bps in (500, 1000):
        for n in (20, 40, 60):
            assert not meets_targets(*single_stage(1000, n, tau_bps))
    assert (min_sample_size(1000, 500), min_sample_size(1000, 1000)) == (180, 100)


def test_published_numbers() -> None:
    false_dispute, detection = single_stage(1000, 60, 1000)
    assert (round(float(false_dispute), 4), round(float(detection), 4)) == (0.0254, 0.9728)
    dispute, cost = two_stage(1000, TwoStage(20, 40, 0, 3), 500, 25)
    assert (round(float(dispute), 4), round(float(cost), 1)) == (0.0477, 36.0)
    assert round(float(two_stage(1000, TwoStage(20, 40, 0, 3), 500, 5)[1]), 1) == 23.9


def test_target_rules_meet_both_targets() -> None:
    for tau_bps, rule in TARGET_RULES.items():
        false_dispute, _ = two_stage(1000, rule, tau_bps, tau_bps * 1000 // 20_000)
        detection, _ = two_stage(1000, rule, tau_bps, 2 * tau_bps * 1000 // 10_000)
        assert meets_targets(false_dispute, detection)
        assert false_dispute < Fraction(1, 100)


def test_tables_render_and_reject_small_batches() -> None:
    assert "smallest n that does" in design_table()
    assert "20+80 a=1 r=10" in two_stage_table()
    with pytest.raises(ValueError):
        two_stage(50, TwoStage(), 500, 5)
