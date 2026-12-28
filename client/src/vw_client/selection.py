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


NEAR_TIE_BPS = 500  # untried pairs this close to the cheapest expected charge count as equally cheap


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


def expected_charge(agreement: Fraction, cost_a: int, cost_b: int, trusted_cost: int | Fraction) -> Fraction:
    """What the caller should expect to pay for the pair. Costs are all-in (price plus the caller's fee half).

    On agreement both are paid. Otherwise the trusted provider is paid and at most one of the two
    can have matched it; the dearer one is assumed.
    """
    return agreement * (cost_a + cost_b) + (1 - agreement) * (trusted_cost + max(cost_a, cost_b))


def split_cost(mid_cost: int | None, top_cost: int, mid_settles: Fraction) -> Fraction:
    """What the rungs above a pair cost on average when it disagrees: the mid rung always, the last one for the
    share of splits (1 - `mid_settles`) the mid rung does not settle; without a mid rung, the last one."""
    return Fraction(top_cost) if mid_cost is None else mid_cost + (1 - mid_settles) * top_cost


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
    trusted_cost: int | Fraction,
    max_total_cost: int | None = None,
    exclude: Collection[Address] = (),
    policy: PairingPolicy = PairingPolicy(),
    families: Mapping[Address, str] | None = None,
    operators: Mapping[Address, str] | None = None,
    require: Collection[Address] = (),
    prior: Collection[Address] | None = None,
) -> tuple[ProviderRecord, ProviderRecord]:
    """The pair for one job. Raises NotEnoughProviders if no pair of eligible providers fits the cost cap.

    `require`: only pairs that contain every one of these providers are candidates (a provider already
    known to hold an answer for the request, when its partner is being replaced).

    `trusted_cost` is the caller's all-in cost of a disagreement: the trusted provider's, or with a mid rung
    `split_cost`, what the rungs above the pair come to on average.

    1. Candidates: every pair of eligible providers (eligibility as in SPEC section 5) whose two
       all-in costs fit `max_total_cost`.
    2. Minimum evidence: if a provider in some candidate pair has fewer than `min_jobs` jobs in the
       class, take the candidate pair whose (fewer jobs, more jobs) is smallest, and of those one
       at random within NEAR_TIE_BPS of the lowest `expected_charge`: finding out about a provider is no
       reason to overpay for it, and jobs that leave no record must not all go to the one cheapest pair.
    3. Exploration: otherwise, with probability `explore_bps / 10000`, take a candidate pair
       uniformly at random.
    4. Exploitation: otherwise take the candidate pair with the lowest `expected_charge`.
    With prior supplied (empty for a first agent step), count both preparations
    even on a split. This estimates attempted work from bids. It does not change
    the settlement rule, assume any cache discount or establish independent quality.
    For a continuing run prefer the greatest overlap with the previous pair on
    ties in 2 and 4. Never relax evidence, eligibility, exploration or the cost band.
    Remaining ties are broken uniformly at random.

    `families` names each provider's vendor family. When given, only pairs from two different
    families are candidates: two models from one vendor tend to make the same mistake, and their
    agreement is then not evidence. A provider it does not name is a family of its own.
    `operators` does the same for who runs each provider: one operator can make both answers the same,
    whatever the models. Different names do not prove separate control, only the same name disproves it.
    """
    pool = sorted(eligible(records, task_class, budget, fee_bps, exclude), key=lambda r: r.address)
    cost = {r.address: all_in(r.price, fee_bps) for r in pool}
    pairs = [
        pair
        for pair in combinations(pool, 2)
        if (max_total_cost is None or cost[pair[0].address] + cost[pair[1].address] <= max_total_cost)
        and (families is None or different_families(families, pair[0].address, pair[1].address))
        and (operators is None or different_families(operators, pair[0].address, pair[1].address))
        and all(address in (pair[0].address, pair[1].address) for address in require)
    ]
    if not pairs:
        raise NotEnoughProviders(f"no usable pair among {len(pool)} eligible providers")
    rng.shuffle(pairs)  # so that min() below breaks ties at random, independent of input order

    def charge(pair: tuple[ProviderRecord, ProviderRecord]) -> Fraction:
        a, b = pair
        agreement = expected_agreement(history.get(task_class, a.address, b.address), a, b, policy.prior_weight)
        if prior is not None:
            return cost[a.address] + cost[b.address] + (1 - agreement) * trusted_cost
        return expected_charge(agreement, cost[a.address], cost[b.address], trusted_cost)

    def changes(pair: tuple[ProviderRecord, ProviderRecord]) -> int:
        return sum(r.address not in (prior or ()) for r in pair)

    if any(r.jobs < policy.min_jobs for pair in pairs for r in pair):
        fewest = min(sorted((a.jobs, b.jobs)) for a, b in pairs)
        untried = [(charge(pair), pair) for pair in pairs if sorted((pair[0].jobs, pair[1].jobs)) == fewest]
        limit = min(price for price, _ in untried) * (BPS + NEAR_TIE_BPS) / BPS
        return min((pair for price, pair in untried if price <= limit), key=changes)
    if rng.randrange(BPS) < policy.explore_bps:
        return pairs[0]  # already uniformly shuffled
    return min(pairs, key=lambda pair: (charge(pair), changes(pair)))


def score_pairs(
    records: Sequence[ProviderRecord],
    history: PairHistory,
    task_class: bytes,
    fee_bps: int,
    *,
    mid_cost: int | None,
    top_cost: int,
    mid_settles: Fraction,
    policy: PairingPolicy = PairingPolicy(),
    families: Mapping[Address, str] | None = None,
    operators: Mapping[Address, str] | None = None,
    max_total_cost: int | None = None,
) -> list[dict[str, object]]:
    """Every candidate pair with what the selector knows of it and two prices of a job, for routing studies.
    It chooses nothing. `current` prices a split at the first rung above the pair only, as the selector did
    until December 2026. `full`, what `select_pair_by_agreement` ranks by when it is given `split_cost`, prices a split through the ladder: the mid rung, then the last rung with
    probability 1 - `mid_settles` (the share of past splits in the class the mid rung settled); without a
    mid rung, the last rung. Both are expected caller charges, not the operator's upstream spend."""
    cost = {r.address: all_in(r.price, fee_bps) for r in records}
    rows: list[dict[str, object]] = []
    for a, b in combinations(sorted(records, key=lambda r: r.address), 2):
        if families is not None and not different_families(families, a.address, b.address):
            continue
        if operators is not None and not different_families(operators, a.address, b.address):
            continue
        if max_total_cost is not None and cost[a.address] + cost[b.address] > max_total_cost:
            continue
        pair = history.get(task_class, a.address, b.address)
        agreement = expected_agreement(pair, a, b, policy.prior_weight)
        split_rungs = split_cost(mid_cost, top_cost, mid_settles)
        rows.append(
            {
                "a": "0x" + a.address.hex(), "b": "0x" + b.address.hex(), "jobs": pair.jobs, "agreed": pair.agreed,
                "pass_a": float(pass_rate(a)), "pass_b": float(pass_rate(b)), "agreement": round(float(agreement), 4),
                "cost_a": cost[a.address], "cost_b": cost[b.address],
                "current": round(float(expected_charge(agreement, cost[a.address], cost[b.address], mid_cost or top_cost))),
                "full": round(float(agreement * (cost[a.address] + cost[b.address])
                                    + (1 - agreement) * (split_rungs + max(cost[a.address], cost[b.address])))),
            }
        )  # fmt: skip
    return rows
