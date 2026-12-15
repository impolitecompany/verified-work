"""Provider ranking and random pairing, SPEC section 5. Pure functions, exact arithmetic.

v0.1: "price" in the ranking is the caller's all-in cost, price plus the caller's half of the fee.
"""

from __future__ import annotations

import random
from collections.abc import Collection, Sequence
from fractions import Fraction
from itertools import combinations

from .model import Address, ProviderRecord, all_in

TOP_M = 3


class NotEnoughProviders(Exception):
    """Fewer than two eligible providers, or no pair fits the cost cap."""


def pass_rate(record: ProviderRecord) -> Fraction:
    return Fraction(record.passes + 1, record.jobs + 2)


def score(record: ProviderRecord, budget: int, fee_bps: int = 0) -> Fraction:
    """passRate * (value - cost) with value = budget and cost = the caller's all-in charge."""
    return pass_rate(record) * (budget - all_in(record.price, fee_bps))


def eligible(
    records: Sequence[ProviderRecord],
    task_class: bytes,
    budget: int,
    fee_bps: int = 0,
    exclude: Collection[Address] = (),
) -> list[ProviderRecord]:
    """Records of this task class with all-in cost <= budget and score > 0 (so cost < budget)."""
    return [
        r
        for r in records
        if r.task_class == task_class
        and r.address not in exclude
        and all_in(r.price, fee_bps) <= budget
        and score(r, budget, fee_bps) > 0
    ]


def rank(
    records: Sequence[ProviderRecord],
    task_class: bytes,
    budget: int,
    rng: random.Random,
    fee_bps: int = 0,
    m: int = TOP_M,
    exclude: Collection[Address] = (),
) -> list[ProviderRecord]:
    """Top `m` eligible providers by score, best first. Equal scores are ordered at random.

    The pool is sorted by address before shuffling so the result depends only on the set of
    records and the rng, never on the input order.
    """
    pool = sorted(eligible(records, task_class, budget, fee_bps, exclude), key=lambda r: r.address)
    rng.shuffle(pool)
    pool.sort(key=lambda r: score(r, budget, fee_bps), reverse=True)  # stable: shuffle breaks ties
    return pool[:m]


def pick_pair(
    top: Sequence[ProviderRecord],
    rng: random.Random,
    max_total_cost: int | None = None,
    fee_bps: int = 0,
) -> tuple[ProviderRecord, ProviderRecord]:
    """Pick 2 of `top` uniformly at random. With a cap, uniform over the pairs whose all-in costs fit it."""
    pairs = [
        pair
        for pair in combinations(top, 2)
        if max_total_cost is None
        or all_in(pair[0].price, fee_bps) + all_in(pair[1].price, fee_bps) <= max_total_cost
    ]
    if not pairs:
        raise NotEnoughProviders(f"no usable pair among {len(top)} ranked providers")
    return rng.choice(pairs)


def select_pair(
    records: Sequence[ProviderRecord],
    task_class: bytes,
    budget: int,
    rng: random.Random,
    fee_bps: int = 0,
    max_total_cost: int | None = None,
    exclude: Collection[Address] = (),
) -> tuple[ProviderRecord, ProviderRecord]:
    top = rank(records, task_class, budget, rng, fee_bps, exclude=exclude)
    return pick_pair(top, rng, max_total_cost, fee_bps)
