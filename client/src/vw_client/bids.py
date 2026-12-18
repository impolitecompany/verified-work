"""A provider's standing bid: the price at which being paid only on agreement still covers its costs.

A provider that buys its answers upstream pays for every call, but the market pays it only when its
answer matches the final one. So the price it must ask is its cost per call divided by the share of
calls it is paid for, plus a margin, and grossed up for the half of the fee the contract takes from
the provider:

    expected cost per paid job = mean upstream cost per call / pass rate
    floor                      = the smallest price whose net (price - half fee) covers that
    bid                        = the smallest price whose net covers that times (1 + margin)

Both are measured per task class over a rolling window of the provider's own calls. The bid is
never below the floor. Costs are integer nano-dollars (1 USD = 10^9); prices are integers in the
settlement token's base units (6 decimals, so one unit is 1000 nano-dollars). Exact arithmetic.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from fractions import Fraction

NANO_PER_UNIT = 1_000  # a 6-decimal dollar token


@dataclass(frozen=True)
class BidPolicy:
    margin_bps: int = 2_000  # 20% over expected cost
    window: int = 200  # calls remembered per task class, for cost and for pass rate
    prior_jobs: int = 10  # how many calls the prior pass rate counts for
    prior_pass_bps: int = 7_000  # pass rate assumed before anything is observed
    min_price: int = 1  # never bid below one base unit
    nano_per_unit: int = NANO_PER_UNIT

    def __post_init__(self) -> None:
        if self.margin_bps < 0 or self.window <= 0 or self.prior_jobs <= 0 or self.min_price <= 0:
            raise ValueError("margin must not be negative; window, prior_jobs and min_price must be positive")
        if not 0 < self.prior_pass_bps <= 10_000:
            raise ValueError("prior_pass_bps must be within 1..10000")


def _ceil(value: Fraction) -> int:
    return -(-value.numerator // value.denominator)


def gross_up(net: int, fee_bps: int) -> int:
    """The smallest price p with p - floor(p * fee_bps / 20000) >= net."""
    price = max(0, net)
    while price - price * fee_bps // 20000 < net:
        price += 1
    return price


class _ClassStats:
    def __init__(self, window: int) -> None:
        self.costs: deque[int] = deque(maxlen=window)
        self.outcomes: deque[bool] = deque(maxlen=window)


class StandingBid:
    """Rolling upstream cost and pass rate per task class, and the bid that follows from them.

    `initial_cost_nano` is what a call is assumed to cost before one has been made: for a wrapped
    directory model, the price its service posts.
    """

    def __init__(self, fee_bps: int, initial_cost_nano: int, policy: BidPolicy | None = None) -> None:
        if initial_cost_nano < 0:
            raise ValueError("initial_cost_nano must not be negative")
        self.fee_bps = fee_bps
        self.initial_cost_nano = initial_cost_nano
        self.policy = policy or BidPolicy()
        self._classes: dict[str, _ClassStats] = {}

    def _stats(self, task_class: str) -> _ClassStats:
        return self._classes.setdefault(task_class, _ClassStats(self.policy.window))

    def observe_cost(self, task_class: str, cost_nano: int) -> None:
        """One upstream call was paid for."""
        self._stats(task_class).costs.append(max(0, cost_nano))

    def observe_outcome(self, task_class: str, paid: bool) -> None:
        """One call's job was judged: the provider was paid for it, or it was not."""
        self._stats(task_class).outcomes.append(paid)

    def mean_cost_nano(self, task_class: str) -> Fraction:
        """The class's own observed mean. A class with no call yet takes the mean of every call observed in
        any class: one provider buys the same upstream request (one model, one `max_tokens`) whatever the task
        class, so a call in one class says what a call costs in another. Only with no call at all is it the
        starting estimate."""
        costs = self._stats(task_class).costs
        if costs:
            return Fraction(sum(costs), len(costs))
        pooled = [cost for stats in self._classes.values() for cost in stats.costs]
        return Fraction(sum(pooled), len(pooled)) if pooled else Fraction(self.initial_cost_nano)

    def pass_rate(self, task_class: str) -> Fraction:
        """Observed passes blended with the prior, so it is never 0 and moves slowly at first."""
        outcomes = self._stats(task_class).outcomes
        policy = self.policy
        prior_passes = Fraction(policy.prior_jobs * policy.prior_pass_bps, 10_000)
        return (sum(outcomes) + prior_passes) / (len(outcomes) + policy.prior_jobs)

    def expected_cost_nano(self, task_class: str) -> Fraction:
        """Upstream cost per job the provider is actually paid for."""
        return self.mean_cost_nano(task_class) / self.pass_rate(task_class)

    def floor(self, task_class: str) -> int:
        """The lowest price that does not lose money in expectation."""
        net = _ceil(self.expected_cost_nano(task_class) / self.policy.nano_per_unit)
        return max(self.policy.min_price, gross_up(net, self.fee_bps))

    def price(self, task_class: str) -> int:
        """The standing bid: expected cost plus the margin, never below the floor."""
        with_margin = self.expected_cost_nano(task_class) * (10_000 + self.policy.margin_bps) / 10_000
        net = _ceil(with_margin / self.policy.nano_per_unit)
        return max(self.floor(task_class), gross_up(net, self.fee_bps))

    def snapshot(self, task_class: str) -> dict[str, float | int]:
        stats = self._stats(task_class)
        return {
            "calls": len(stats.costs),
            "judged": len(stats.outcomes),
            "mean_cost_nano": float(self.mean_cost_nano(task_class)),
            "pass_rate": float(self.pass_rate(task_class)),
            "expected_cost_nano": float(self.expected_cost_nano(task_class)),
            "floor": self.floor(task_class),
            "price": self.price(task_class),
        }
