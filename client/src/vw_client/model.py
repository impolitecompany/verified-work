"""Shared records, job states and exceptions for the backend and the job runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum

Address = bytes  # 20 raw bytes
BPS = 10_000
MAX_FEE_BPS = 2_000


def half_fee(price: int, fee_bps: int) -> int:
    """SPEC v0.1 split fee: the caller and the provider each carry floor(p * feeBps / 20000)."""
    return price * fee_bps // (2 * BPS)


def all_in(price: int, fee_bps: int) -> int:
    """What the caller is charged for a paid provider: price plus the caller's half of the fee."""
    return price + half_fee(price, fee_bps)


class JobState(IntEnum):
    """SPEC section 2 states, numbered in spec order."""

    OPEN = 0
    COMMITTED = 1
    REVEALED = 2
    PASSED = 3
    ESCALATED = 4
    RESOLVED = 5
    REFUNDED = 6


TERMINAL = frozenset({JobState.PASSED, JobState.RESOLVED, JobState.REFUNDED})


@dataclass(frozen=True)
class ProviderRecord:
    """Reputation and standing price of one provider in one task class."""

    address: Address
    task_class: bytes
    jobs: int
    passes: int
    price: int


@dataclass(frozen=True)
class Outcome:
    """SPEC outcome record. `paid` is the provider's standing price if it was paid, else 0."""

    job_id: int
    provider: Address
    task_class: bytes
    paid: int
    matched_final: bool


@dataclass
class Job:
    job_id: int
    caller: Address
    provider_a: Address
    provider_b: Address
    trusted: Address
    task_class: bytes
    spec_hash: bytes
    budget: int
    commit_deadline: int
    reveal_deadline: int
    trusted_deadline: int
    price_a: int
    price_b: int
    price_trusted: int
    fee_bps: int  # total fee, snapshotted at open
    state: JobState = JobState.OPEN
    commitments: dict[Address, bytes] = field(default_factory=dict)
    reveals: dict[Address, bytes] = field(default_factory=dict)
    trusted_hash: bytes | None = None
    final_hash: bytes | None = None
    charges: dict[Address, int] = field(default_factory=dict)  # caller pays p + half, set at settle
    payouts: dict[Address, int] = field(default_factory=dict)  # provider receives p - half
    fee: int = 0  # treasury receives 2 * half per payment
    refund: int = 0

    def price_of(self, provider: Address) -> int:
        return {self.provider_a: self.price_a, self.provider_b: self.price_b, self.trusted: self.price_trusted}[
            provider
        ]


class BackendError(Exception):
    """Base class: any rejected backend call (a revert on chain)."""


class InvalidParams(BackendError):
    pass


class UnknownJob(BackendError):
    pass


class InvalidState(BackendError):
    pass


class NotParticipant(BackendError):
    pass


class DeadlinePassed(BackendError):
    pass


class TooEarly(BackendError):
    pass


class AlreadyCommitted(BackendError):
    pass


class AlreadyRevealed(BackendError):
    pass


class BadReveal(BackendError):
    pass


class PriceNotSet(BackendError):
    pass


class PriceTooHigh(BackendError):
    pass


class BudgetTooSmall(BackendError):
    pass


class InsufficientBalance(BackendError):
    pass
