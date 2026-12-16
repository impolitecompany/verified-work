"""Pairing by expected agreement (proposed for SPEC section 5; the v0.1 rule stays in ranking.py).

The v0.1 rule takes the top three providers by individual score and pairs two of them at random,
which keeps the third-best provider in two of every three jobs. This rule prices each candidate
pair by what the caller should expect to be charged if it is chosen, picks the cheapest, and keeps
exploring on purpose. Everything it reads is public: a provider's jobs and passes per task class
(the outcome records) and, per pair and class, how many jobs the two did together and how many of
those passed by agreement (the two providers of a job and its final state).

Pure functions and exact arithmetic, like ranking.py.
"""

from __future__ import annotations

import random
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations

from .model import BPS, Address, ProviderRecord, all_in
from .ranking import NotEnoughProviders, eligible, pass_rate


@dataclass(frozen=True)
class PairRecord:
    """How one unordered pair of providers has done together in one task class."""

    task_class: bytes
    first: Address  # first < second, as bytes
    second: Address
    jobs: int  # settled jobs the two were paired on
    agreed: int  # those that passed by agreement


@dataclass(frozen=True)
class PairingPolicy:
    explore_bps: int = 500  # share of jobs given to a uniformly random pair, in basis points
    min_jobs: int = 3  # a provider with fewer jobs in the class is tried before anything is exploited
    prior_weight: int = 8  # how many jobs of pair history the individual pass rates count for

    def __post_init__(self) -> None:
        if not 0 <= self.explore_bps <= BPS or self.min_jobs < 0 or self.prior_weight <= 0:
            raise ValueError("explore_bps within 0..10000, min_jobs >= 0, prior_weight > 0")


class PairHistory:
    """Pair records by task class. Fed by `run_job`; can be rebuilt from public job outcomes."""

    def __init__(self, records: Iterable[PairRecord] = ()) -> None:
        self._counts: dict[tuple[bytes, Address, Address], list[int]] = {}
        for record in records:
            first, second = sorted((record.first, record.second))
            entry = self._counts.setdefault((record.task_class, first, second), [0, 0])
            entry[0] += record.jobs
            entry[1] += record.agreed

    def observe(self, task_class: bytes, a: Address, b: Address, agreed: bool) -> None:
        """Count one settled job of the pair. `agreed` means it passed without the trusted provider."""
        first, second = sorted((a, b))
        entry = self._counts.setdefault((task_class, first, second), [0, 0])
        entry[0] += 1
        entry[1] += int(agreed)

    def get(self, task_class: bytes, a: Address, b: Address) -> PairRecord:
        first, second = sorted((a, b))
        jobs, agreed = self._counts.get((task_class, first, second), (0, 0))
        return PairRecord(task_class, first, second, jobs, agreed)

    def records(self, task_class: bytes | None = None) -> list[PairRecord]:
        return [
            PairRecord(cls, first, second, jobs, agreed)
            for (cls, first, second), (jobs, agreed) in sorted(self._counts.items())
            if task_class is None or cls == task_class
        ]


def expected_agreement(pair: PairRecord, a: ProviderRecord, b: ProviderRecord, prior_weight: int) -> Fraction:
    """The pair's own agreement rate, shrunk towards the product of the two SPEC pass rates.

    With no history together the estimate is passRate(a) * passRate(b): what two providers that
    fail independently would agree on. Each job together moves it towards what the pair really did.
    """
    prior = pass_rate(a) * pass_rate(b)
    return (pair.agreed + prior_weight * prior) / (pair.jobs + prior_weight)


def expected_charge(agreement: Fraction, cost_a: int, cost_b: int, trusted_cost: int) -> Fraction:
    """What the caller should expect to pay for the pair. Costs are all-in (price plus the caller's fee half).

    On agreement both are paid. Otherwise the trusted provider is paid and at most one of the two
    can have matched it; the dearer one is assumed.
    """
    return agreement * (cost_a + cost_b) + (1 - agreement) * (trusted_cost + max(cost_a, cost_b))


def different_families(families: Mapping[Address, str], a: Address, b: Address) -> bool:
    family_a, family_b = families.get(a), families.get(b)
    return family_a is None or family_b is None or family_a != family_b


def select_pair_by_agreement(
    records: Sequence[ProviderRecord],
    history: PairHistory,
    task_class: bytes,
    budget: int,
    rng: random.Random,
    fee_bps: int = 0,
    *,
    trusted_cost: int,
    max_total_cost: int | None = None,
    exclude: Collection[Address] = (),
    policy: PairingPolicy = PairingPolicy(),
    families: Mapping[Address, str] | None = None,
    require: Collection[Address] = (),
) -> tuple[ProviderRecord, ProviderRecord]:
    """The pair for one job. Raises NotEnoughProviders if no pair of eligible providers fits the cost cap.

    `require`: only pairs that contain every one of these providers are candidates (a provider already
    known to hold an answer for the request, when its partner is being replaced).

    `trusted_cost` is the caller's all-in cost of the trusted provider: what a disagreement costs.

    1. Candidates: every pair of eligible providers (eligibility as in SPEC section 5) whose two
       all-in costs fit `max_total_cost`.
    2. Minimum evidence: if a provider in some candidate pair has fewer than `min_jobs` jobs in the
       class, take the candidate pair whose (fewer jobs, more jobs) is smallest.
    3. Exploration: otherwise, with probability `explore_bps / 10000`, take a candidate pair
       uniformly at random.
    4. Exploitation: otherwise take the candidate pair with the lowest `expected_charge`.
    Ties in 2 and 4 are broken uniformly at random.

    `families` names each provider's vendor family. When given, only pairs from two different
    families are candidates: two models from one vendor tend to make the same mistake, and their
    agreement is then not evidence. A provider it does not name is a family of its own.
    """
    pool = sorted(eligible(records, task_class, budget, fee_bps, exclude), key=lambda r: r.address)
    cost = {r.address: all_in(r.price, fee_bps) for r in pool}
    pairs = [
        pair
        for pair in combinations(pool, 2)
        if (max_total_cost is None or cost[pair[0].address] + cost[pair[1].address] <= max_total_cost)
        and (families is None or different_families(families, pair[0].address, pair[1].address))
        and all(address in (pair[0].address, pair[1].address) for address in require)
    ]
    if not pairs:
        raise NotEnoughProviders(f"no usable pair among {len(pool)} eligible providers")
    rng.shuffle(pairs)  # so that min() below breaks ties at random, independent of input order

    if any(r.jobs < policy.min_jobs for pair in pairs for r in pair):
        return min(pairs, key=lambda pair: tuple(sorted((pair[0].jobs, pair[1].jobs))))
    if rng.randrange(BPS) < policy.explore_bps:
        return pairs[0]  # already uniformly shuffled

    def charge(pair: tuple[ProviderRecord, ProviderRecord]) -> Fraction:
        a, b = pair
        agreement = expected_agreement(history.get(task_class, a.address, b.address), a, b, policy.prior_weight)
        return expected_charge(agreement, cost[a.address], cost[b.address], trusted_cost)

    return min(pairs, key=charge)
