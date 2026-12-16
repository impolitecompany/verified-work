"""Choosing an audit design: single-stage (n, tolerance) grid and the two-stage rule.

All numbers are exact hypergeometric probabilities. Targets used throughout:
- false disputes: an honest provider whose true error is half the tolerance is disputed < 1%;
- detection: a provider at twice the tolerance is disputed >= 90%.
"""

from __future__ import annotations

from fractions import Fraction

from .audit import TwoStage, threshold
from .power import p_dispute_exact, pmf, wrong_count

DESIGN_BATCH = 1000
DESIGN_SAMPLE_SIZES = (20, 40, 60)
DESIGN_TAUS_BPS = (500, 1000)
MAX_FALSE_DISPUTE = Fraction(1, 100)
MIN_DETECTION = Fraction(9, 10)
HONEST_X_BPS = (50, 250)
# Two-stage rules that meet both targets at B = 1000 (found by exact evaluation, not optimised).
TARGET_RULES = {500: TwoStage(40, 140, 1, 9), 1000: TwoStage(20, 80, 1, 10)}


def single_stage(batch: int, n: int, tau_bps: int) -> tuple[Fraction, Fraction]:
    """(false-dispute rate at tau/2, detection rate at 2 * tau) for the SPEC single-stage rule."""
    false_dispute = p_dispute_exact(batch, n, tau_bps, wrong_count(batch, tau_bps // 2))
    detection = p_dispute_exact(batch, n, tau_bps, wrong_count(batch, 2 * tau_bps))
    return false_dispute, detection


def meets_targets(false_dispute: Fraction, detection: Fraction) -> bool:
    return false_dispute < MAX_FALSE_DISPUTE and detection >= MIN_DETECTION


def min_sample_size(batch: int, tau_bps: int) -> int | None:
    """Smallest single-stage n that meets both targets, or None if no n up to the batch does."""
    for n in range(5, batch + 1):
        if meets_targets(*single_stage(batch, n, tau_bps)):
            return n
    return None


def two_stage(batch: int, rule: TwoStage, tau_bps: int, wrong: int) -> tuple[Fraction, Fraction]:
    """(P(dispute), expected number of receipts rerun) for the two-stage rule, exactly.

    Stage two draws n2 from the batch minus the n1 already drawn, so its wrong count is
    hypergeometric on (batch - n1, wrong - k1).
    """
    if batch < rule.n1 + rule.n2:
        raise ValueError("batch is smaller than n1 + n2")
    combined_limit = threshold(tau_bps, rule.n1 + rule.n2)
    dispute = Fraction(0)
    second_stage = Fraction(0)
    for k1 in range(rule.accept_max + 1, min(rule.n1, wrong) + 1):
        p1 = pmf(batch, wrong, rule.n1, k1)
        if k1 > rule.dispute_above:
            dispute += p1
            continue
        second_stage += p1
        accept2 = sum(
            pmf(batch - rule.n1, wrong - k1, rule.n2, k2) for k2 in range(combined_limit - k1 + 1)
        )
        dispute += p1 * (1 - accept2)
    return dispute, rule.n1 + rule.n2 * second_stage


def design_table(batch: int = DESIGN_BATCH) -> str:
    lines = [
        f"Single-stage designs, B = {batch}: dispute when wrong > t = floor(tau * n)",
        "false = P(dispute) at true error tau/2 (target < 1%); detect = P(dispute) at 2*tau (target >= 90%)",
        "",
        f"{'tau':>4} {'n':>4} {'t':>3} {'false':>8} {'detect':>8}  meets both",
    ]
    for tau_bps in DESIGN_TAUS_BPS:
        for n in DESIGN_SAMPLE_SIZES:
            false_dispute, detection = single_stage(batch, n, tau_bps)
            verdict = "yes" if meets_targets(false_dispute, detection) else "no"
            lines.append(
                f"{tau_bps / 100:>3g}% {n:>4} {threshold(tau_bps, n):>3} "
                f"{float(false_dispute):>8.4f} {float(detection):>8.4f}  {verdict}"
            )
        smallest = min_sample_size(batch, tau_bps)
        if smallest is not None:
            false_dispute, detection = single_stage(batch, smallest, tau_bps)
            lines.append(
                f"{tau_bps / 100:>3g}% {smallest:>4} {threshold(tau_bps, smallest):>3} "
                f"{float(false_dispute):>8.4f} {float(detection):>8.4f}  yes (smallest n that does)"
            )
    return "\n".join(lines)


def two_stage_table(batch: int = DESIGN_BATCH) -> str:
    header = " ".join(f"{'x=' + format(x / 100, 'g') + '%':>13}" for x in HONEST_X_BPS)
    lines = [
        f"Two-stage rule, B = {batch}: rerun n1; accept if wrong <= a; dispute if wrong > r;",
        "otherwise rerun n2 more and dispute when wrong > floor(tau * (n1 + n2)).",
        "Each cell is P(dispute) / expected receipts rerun. Single-stage rows are for comparison.",
        "",
        f"{'tau':>4} {'rule':<20} {header} {'x=tau/2':>13} {'x=2*tau':>13}  meets both",
    ]
    for tau_bps in DESIGN_TAUS_BPS:
        xs = (*HONEST_X_BPS, tau_bps // 2, 2 * tau_bps)
        rows: list[tuple[str, list[tuple[Fraction, Fraction]]]] = []
        for rule in (TwoStage.for_tolerance(tau_bps), TARGET_RULES[tau_bps]):
            name = f"{rule.n1}+{rule.n2} a={rule.accept_max} r={rule.dispute_above}"
            rows.append((name, [two_stage(batch, rule, tau_bps, wrong_count(batch, x)) for x in xs]))
        for n in (*DESIGN_SAMPLE_SIZES, min_sample_size(batch, tau_bps)):
            if n is not None:
                single = [p_dispute_exact(batch, n, tau_bps, wrong_count(batch, x)) for x in xs]
                rows.append((f"single n={n}", [(p, Fraction(n)) for p in single]))
        for name, points in rows:
            cells = " ".join(f"{float(p):.4f} / {float(cost):5.1f}".rjust(13) for p, cost in points)
            verdict = "yes" if meets_targets(points[2][0], points[3][0]) else "no"
            lines.append(f"{tau_bps / 100:>3g}% {name:<20} {cells}  {verdict}")
    return "\n".join(lines)
