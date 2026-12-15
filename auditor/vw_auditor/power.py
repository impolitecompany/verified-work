"""Exact audit power and the bond that makes cheating unprofitable.

The number of wrong receipts in a uniform sample without replacement is hypergeometric, so
P(dispute) is a finite sum of binomial coefficients. Nothing here is simulated.

Run `python -m vw_auditor.power` for the tables.
"""

from __future__ import annotations

import argparse
from fractions import Fraction
from math import ceil, comb

from .audit import MIN_SAMPLE_SIZE, threshold

BATCH_SIZES = (100, 1000)
SAMPLE_SIZES = (10, 20, 40)
TAU_BPS = 500
X_BPS = (20, 500, 1000, 2500, 5000, 10_000)


def wrong_count(batch: int, x_bps: int) -> int:
    """Wrong receipts for a wrong share x: ceil(x * B), so the share is at least x."""
    return -(-x_bps * batch // 10_000)


def pmf(batch: int, wrong: int, n: int, k: int) -> Fraction:
    """Hypergeometric P(exactly k wrong in a sample of n from batch containing `wrong` wrong)."""
    if k < 0 or k > wrong or n - k < 0 or n - k > batch - wrong:
        return Fraction(0)
    return Fraction(comb(wrong, k) * comb(batch - wrong, n - k), comb(batch, n))


def p_dispute_exact(batch: int, n: int, tau_bps: int, wrong: int) -> Fraction:
    """P(sample wrong count > floor(tau * n)) with `wrong` wrong among `batch` paid receipts."""
    if not 0 <= wrong <= batch:
        raise ValueError("wrong must be between 0 and batch")
    size = min(n, batch)
    if size < MIN_SAMPLE_SIZE:
        return Fraction(0)
    limit = threshold(tau_bps, size)
    accept = sum(comb(wrong, k) * comb(batch - wrong, size - k) for k in range(limit + 1))
    return 1 - Fraction(accept, comb(batch, size))


def p_dispute(batch: int, n: int, tau_bps: int, x_bps: int) -> float:
    return float(p_dispute_exact(batch, n, tau_bps, wrong_count(batch, x_bps)))


def min_bond(price: int, batch: int, x_bps: int, p_detect: Fraction | float) -> int | None:
    """Smallest bond with p_detect * bond >= gain, where gain = wrong_count * price.

    Junk answers cost the provider nothing, so the whole payment for them is gain.
    Returns None when p_detect is 0: no bond deters a share that is never disputed.
    """
    gain = wrong_count(batch, x_bps) * price
    if p_detect <= 0:
        return None if gain > 0 else 0
    return ceil(Fraction(gain) / Fraction(p_detect))


def worst_case_bond(price: int, batch: int, n: int, tau_bps: int) -> tuple[int, int]:
    """(bond, wrong count) maximising the needed bond over every share that breaks the claim.

    Shares within tolerance (wrong <= floor(tau * B)) are what the claim permits, so they are
    not cheating and are excluded.
    """
    best = (0, 0)
    for wrong in range(tau_bps * batch // 10_000 + 1, batch + 1):
        p = p_dispute_exact(batch, n, tau_bps, wrong)
        if p == 0:
            raise ValueError(f"{wrong} wrong of {batch} is never disputed; no finite bond exists")
        best = max(best, (ceil(Fraction(wrong * price) / p), wrong))
    return best


def _pct(bps: int) -> str:
    return f"{bps / 100:g}%"


def power_table(tau_bps: int = TAU_BPS) -> str:
    lines = [
        f"P(dispute), exact hypergeometric, tau = {_pct(tau_bps)}",
        "wrong = ceil(x * B); dispute when sample wrong count > t = floor(tau * n)",
        "",
        f"{'B':>5} {'n':>3} {'t':>2}  " + " ".join(f"{'x=' + _pct(x):>9}" for x in X_BPS),
    ]
    for batch in BATCH_SIZES:
        for n in SAMPLE_SIZES:
            cells = " ".join(f"{p_dispute(batch, n, tau_bps, x):>9.4f}" for x in X_BPS)
            lines.append(f"{batch:>5} {n:>3} {threshold(tau_bps, min(n, batch)):>2}  {cells}")
    return "\n".join(lines)


def bond_table(price: int, tau_bps: int = TAU_BPS) -> str:
    def money(units: int | None) -> str:
        return "none" if units is None else f"{units / 1e6:.2f}"

    violating = [x for x in X_BPS if x > tau_bps]
    lines = [
        f"Minimum bond (token, 6 decimals) at price {price / 1e6:.2f} per job, tau = {_pct(tau_bps)}",
        "bond >= wrong * price / P(dispute); worst case is over every wrong count > floor(tau * B)",
        "",
        f"{'B':>5} {'n':>3}  "
        + " ".join(f"{'x=' + _pct(x):>9}" for x in violating)
        + f"  {'worst':>9} {'at wrong':>8}",
    ]
    for batch in BATCH_SIZES:
        for n in SAMPLE_SIZES:
            bonds = [
                min_bond(price, batch, x, p_dispute_exact(batch, n, tau_bps, wrong_count(batch, x)))
                for x in violating
            ]
            worst, at = worst_case_bond(price, batch, n, tau_bps)
            cells = " ".join(f"{money(b):>9}" for b in bonds)
            lines.append(f"{batch:>5} {n:>3}  {cells}  {money(worst):>9} {at:>8}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--price", type=int, default=1_000_000, help="price per job, 6-decimal units")
    args = parser.parse_args()
    print(power_table())
    print()
    print(bond_table(args.price))
    from .designs import design_table, two_stage_table  # designs imports this module

    print()
    print(design_table())
    print()
    print(two_stage_table())


if __name__ == "__main__":
    main()
