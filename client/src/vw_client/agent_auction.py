"""Offline V4 selection for a single editable draft. No dispatch, reservations or signing.

Inputs are normalized by a trusted caller. An offer must represent confirmed delivery
terms, never a V3 agreement-contingent quote. One decision covers one unsigned turn.
All money in integer micro-USD, times in milliseconds, rates in basis points.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from fractions import Fraction

BPS = 10_000


def _units(*amounts: int) -> None:
    if any(type(n) is not int or n < 0 for n in amounts):
        raise ValueError("expected nonnegative integer units")


@dataclass(frozen=True)
class Scope:
    account: str
    run: str
    policy: str  # includes task, state schema and delivery rules

    def __post_init__(self) -> None:
        if not (self.account and self.run and self.policy):
            raise ValueError("missing scope")


@dataclass(frozen=True)
class Endpoint:
    operator: str
    provider: str
    revision: str  # endpoint and model version

    def __post_init__(self) -> None:
        if not (self.operator and self.provider and self.revision):
            raise ValueError("missing endpoint identity")


@dataclass(frozen=True)
class Repeat:
    """Already authenticated offer for this exact scope and endpoint.

    The price must hold even on cache miss. A measured speed benefit alone
    can be modeled by retaining the full bid. Cold exposure is always reserved.
    """

    scope: Scope
    endpoint: Endpoint
    quote_id: str
    valid_until_ms: int
    price: int
    p95_ms: int


@dataclass(frozen=True)
class Offer:
    endpoint: Endpoint
    quote_id: str
    policy: str
    valid_until_ms: int
    bid: int
    overhead: int  # includes controls, failed effort and all non-generator variable costs
    cold_max: int  # total cold ceiling before any transfer to another provider
    billed_floor_bps: int | None
    usable_floor_bps: int | None  # billable AND independently usable
    p95_ms: int | None
    eligible: bool  # trusted subset, permissions, approval, quote and capability checks
    quality_ok: bool  # independent per-class evidence, including critical errors
    repeat: Repeat | None = None


@dataclass(frozen=True)
class Turn:
    scope: Scope
    now_ms: int
    deadline_ms: int  # maximum elapsed time
    retail: int
    run_room: int  # after pending customer holds
    account_room: int
    supplier_room: int  # after all open supplier liabilities
    lottery_seed: int
    prior: Endpoint | None = None  # last confirmed endpoint in this scope
    handoff_cost: int = 0
    handoff_ms: int = 0
    unresolved: bool = False
    margin_bps: int = 6000

    def __post_init__(self) -> None:
        _units(
            self.now_ms,
            self.deadline_ms,
            self.retail,
            self.run_room,
            self.account_room,
            self.supplier_room,
            self.lottery_seed,
            self.handoff_cost,
            self.handoff_ms,
            self.margin_bps,
        )
        if not self.retail or not self.deadline_ms or self.margin_bps > BPS:
            raise ValueError("invalid operating terms")


@dataclass(frozen=True)
class Choice:
    endpoint: Endpoint
    quote_id: str
    delivery_bid: int
    reserve: int
    cost: int
    p95_ms: int
    per_usable: Fraction
    move: str


@dataclass(frozen=True)
class Decision:
    choice: Choice | None
    reason: str
    operators: int
    rejected: tuple[tuple[str, str], ...] = ()


def _score(t: Turn, q: Offer) -> Choice | str:
    _units(q.bid, q.overhead, q.cold_max, q.valid_until_ms)
    if q.eligible is not True or q.policy != t.scope.policy:
        return "ineligible"
    if not q.quote_id or not q.bid or q.valid_until_ms <= t.now_ms:
        return "invalid_quote"
    billed, usable, latency = q.billed_floor_bps, q.usable_floor_bps, q.p95_ms
    if q.quality_ok is not True or billed is None or usable is None or latency is None:
        return "missing_evidence"
    _units(billed, usable, latency)
    if not 0 < usable <= billed <= BPS or not latency:
        return "invalid_evidence"
    staying = t.prior == q.endpoint
    switching = t.prior is not None and not staying
    transfer = t.handoff_cost if switching else 0
    reserve = q.cold_max + transfer
    if q.cold_max < q.bid + q.overhead or reserve > t.supplier_room:
        return "cold_budget"
    bid, quote_id = q.bid, q.quote_id
    r = q.repeat
    if staying and r is not None and r.scope == t.scope and r.endpoint == q.endpoint:
        _units(r.price, r.p95_ms, r.valid_until_ms)
        if r.valid_until_ms > t.now_ms and r.quote_id and 0 < r.price <= bid and r.p95_ms:
            bid, latency, quote_id = r.price, r.p95_ms, r.quote_id
    if switching:
        latency += t.handoff_ms
    if latency > t.deadline_ms:
        return "deadline"
    cost = bid + q.overhead + transfer
    if cost * BPS * BPS > t.retail * (BPS - t.margin_bps) * billed:
        return "margin"
    move = "stay" if staying else "switch" if switching else "start"
    return Choice(q.endpoint, quote_id, bid, reserve, cost, latency, Fraction(cost * BPS, usable), move)


def choose(t: Turn, offers: list[Offer]) -> Decision:
    """Evaluate fresh offers before any preparation. Recheck under lock before dispatch.

    One entry per provider. Give no extra lottery tickets to duplicate addresses.
    With a sole operator report the best comparison only, never authorize a purchase.
    """
    if t.unresolved is not False:
        return Decision(None, "reconcile", 0)
    if t.retail > min(t.account_room, t.run_room):
        return Decision(None, "buyer_budget", 0)
    if len({o.endpoint.provider for o in offers}) != len(offers):
        raise ValueError("duplicate provider")
    eligible = []
    rejected = []
    for q in sorted(offers, key=lambda x: x.endpoint.provider):
        result = _score(t, q)
        if isinstance(result, str):
            rejected.append((q.endpoint.provider, result))
        else:
            eligible.append(result)
    if not eligible:
        return Decision(None, "no_offer", 0, tuple(rejected))
    count = len({c.endpoint.operator for c in eligible})

    # Cost first, then end-to-end latency. Avoid a gratuitous handoff on exact ties.
    def key(c: Choice) -> tuple[Fraction, int, bool]:
        return c.per_usable, c.p95_ms, c.move == "switch"

    lowest = min(map(key, eligible))
    tied = [c for c in eligible if key(c) == lowest]
    chosen = random.Random(t.lottery_seed).choice(tied)
    return Decision(chosen, "single_source" if count == 1 else "ranked", count, tuple(rejected))
