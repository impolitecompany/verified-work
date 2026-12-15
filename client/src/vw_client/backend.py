"""Chain backend interface and its in-memory reference implementation (SPEC v0.1 section 2).

MemoryBackend is the executable reference for the Solidity contract. `provider`, `caller` and
`trusted` arguments stand for msg.sender. All money is integer 6-decimal units.
"""

from __future__ import annotations

import copy
from typing import Protocol

from .canonical import commitment as make_commitment
from .clock import Clock
from .model import (
    MAX_FEE_BPS,
    TERMINAL,
    Address,
    AlreadyCommitted,
    AlreadyRevealed,
    BadReveal,
    BudgetTooSmall,
    DeadlinePassed,
    InsufficientBalance,
    InvalidParams,
    InvalidState,
    Job,
    JobState,
    NotParticipant,
    Outcome,
    PriceNotSet,
    PriceTooHigh,
    ProviderRecord,
    TooEarly,
    UnknownJob,
    all_in,
    half_fee,
)

ZERO32 = bytes(32)


class Backend(Protocol):
    """Job lifecycle of SPEC section 2. Every rejected call raises a BackendError subclass."""

    # Read-only for callers. MemoryBackend stores plain attributes; ChainBackend reads the chain.
    @property
    def fee_bps(self) -> int: ...  # total fee in basis points; jobs snapshot it at open
    @property
    def treasury(self) -> Address: ...
    @property
    def chain_id(self) -> int: ...  # chain_id and evaluator_address are bound into every commitment
    @property
    def evaluator_address(self) -> Address: ...

    def now(self) -> int: ...
    def wait_until(self, timestamp: int) -> None: ...
    def open_job(
        self,
        caller: Address,
        provider_a: Address,
        provider_b: Address,
        trusted: Address,
        task_class: bytes,
        spec_hash: bytes,
        budget: int,
        commit_deadline: int,
        reveal_deadline: int,
        max_price_a: int,
        max_price_b: int,
        max_price_trusted: int,
    ) -> int: ...
    def commit(self, job_id: int, provider: Address, commitment: bytes) -> None: ...
    def reveal(self, job_id: int, provider: Address, answer_hash: bytes, salt: bytes) -> None: ...
    def escalate(self, job_id: int) -> None: ...
    def submit_trusted(self, job_id: int, trusted: Address, answer_hash: bytes) -> None: ...
    def settle(self, job_id: int) -> Job: ...
    def get_job(self, job_id: int) -> Job: ...
    def price_of(self, provider: Address, task_class: bytes) -> int: ...
    def provider_records(self, task_class: bytes) -> list[ProviderRecord]: ...
    def outcomes(self, job_id: int) -> list[Outcome]: ...
    def balance_of(self, account: Address) -> int: ...


class LocalBackend(Backend, Protocol):
    """A backend whose token and prices a test or replay may set up: MemoryBackend, or ChainBackend on Anvil."""

    def mint(self, account: Address, amount: int) -> None: ...
    def set_price(self, provider: Address, task_class: bytes, price: int) -> None: ...


class MemoryBackend:
    def __init__(
        self,
        treasury: Address,
        fee_bps: int,
        clock: Clock,
        *,
        chain_id: int,
        evaluator_address: Address,
        trusted_window: int = 3600,
    ) -> None:
        if len(treasury) != 20 or len(evaluator_address) != 20 or trusted_window <= 0 or chain_id < 0:
            raise InvalidParams("bad treasury, evaluator address, chain id or trusted window")
        self.treasury = treasury
        self.chain_id = chain_id
        self.evaluator_address = evaluator_address
        self.trusted_window = trusted_window
        self.fee_bps = 0
        self.set_fee_bps(fee_bps)
        self.escrow = 0  # tokens held for jobs that are not settled yet
        self._clock = clock
        self._balances: dict[Address, int] = {}
        self._prices: dict[tuple[Address, bytes], int] = {}
        self._stats: dict[tuple[Address, bytes], list[int]] = {}  # [jobs, passes]
        self._jobs: dict[int, Job] = {}
        self._outcomes: dict[int, list[Outcome]] = {}
        self._next_job_id = 1

    # ---- clock, operator settings, token ledger, prices ------------------------------

    def now(self) -> int:
        return self._clock.now()

    def wait_until(self, timestamp: int) -> None:
        self._clock.wait_until(timestamp)

    def set_fee_bps(self, fee_bps: int) -> None:
        """Operator setting. Applies to jobs opened afterwards; open jobs keep their snapshot."""
        if not 0 <= fee_bps <= MAX_FEE_BPS:
            raise InvalidParams(f"fee_bps must be within 0..{MAX_FEE_BPS}")
        self.fee_bps = fee_bps

    def mint(self, account: Address, amount: int) -> None:
        """Test faucet; stands in for the ERC-20 and the caller's allowance."""
        if amount < 0:
            raise InvalidParams("negative mint")
        self._credit(account, amount)

    def balance_of(self, account: Address) -> int:
        return self._balances.get(account, 0)

    def set_price(self, provider: Address, task_class: bytes, price: int) -> None:
        """Standing price, set by the provider. Jobs snapshot prices when they open."""
        if len(provider) != 20 or len(task_class) != 32 or price <= 0:
            raise InvalidParams("price must be positive; address 20 bytes; task class 32 bytes")
        self._prices[(provider, task_class)] = price
        self._stats.setdefault((provider, task_class), [0, 0])

    def price_of(self, provider: Address, task_class: bytes) -> int:
        try:
            return self._prices[(provider, task_class)]
        except KeyError:
            raise PriceNotSet(f"0x{provider.hex()} has no price for this task class") from None

    def provider_records(self, task_class: bytes) -> list[ProviderRecord]:
        return [
            ProviderRecord(addr, cls, self._stats[(addr, cls)][0], self._stats[(addr, cls)][1], price)
            for (addr, cls), price in self._prices.items()
            if cls == task_class
        ]

    # ---- lifecycle -------------------------------------------------------------------

    def open_job(
        self,
        caller: Address,
        provider_a: Address,
        provider_b: Address,
        trusted: Address,
        task_class: bytes,
        spec_hash: bytes,
        budget: int,
        commit_deadline: int,
        reveal_deadline: int,
        max_price_a: int,
        max_price_b: int,
        max_price_trusted: int,
    ) -> int:
        if any(len(a) != 20 for a in (caller, provider_a, provider_b, trusted)):
            raise InvalidParams("addresses must be 20 bytes")
        if len(task_class) != 32 or len(spec_hash) != 32:
            raise InvalidParams("task_class and spec_hash must be 32 bytes")
        if len({provider_a, provider_b, trusted}) != 3:
            raise InvalidParams("providerA, providerB and trustedProvider must be distinct")
        if not self.now() < commit_deadline < reveal_deadline:
            raise InvalidParams("need now < commitDeadline < revealDeadline")
        prices = [self.price_of(p, task_class) for p in (provider_a, provider_b, trusted)]
        for price, ceiling in zip(prices, (max_price_a, max_price_b, max_price_trusted), strict=True):
            if price > ceiling:
                raise PriceTooHigh(f"standing price {price} exceeds the caller's maximum {ceiling}")
        needed = sum(all_in(price, self.fee_bps) for price in prices)
        if needed > budget:
            raise BudgetTooSmall(f"prices plus the caller's fee half total {needed}, budget is {budget}")
        if self.balance_of(caller) < budget:
            raise InsufficientBalance(f"caller holds {self.balance_of(caller)}, needs {budget}")
        job_id = self._next_job_id
        self._next_job_id += 1
        self._balances[caller] -= budget
        self.escrow += budget
        self._jobs[job_id] = Job(
            job_id=job_id, caller=caller, provider_a=provider_a, provider_b=provider_b, trusted=trusted,
            task_class=task_class, spec_hash=spec_hash, budget=budget, commit_deadline=commit_deadline,
            reveal_deadline=reveal_deadline, trusted_deadline=reveal_deadline + self.trusted_window,
            price_a=prices[0], price_b=prices[1], price_trusted=prices[2], fee_bps=self.fee_bps,
        )  # fmt: skip
        return job_id

    def commit(self, job_id: int, provider: Address, commitment: bytes) -> None:
        job = self._job(job_id)
        self._require_cheap(job, provider)
        if job.state is not JobState.OPEN:
            raise InvalidState(f"commit needs Open, job is {job.state.name}")
        if self.now() >= job.commit_deadline:
            raise DeadlinePassed("commit deadline passed")
        if provider in job.commitments:
            raise AlreadyCommitted("provider already committed")
        if len(commitment) != 32 or commitment == ZERO32:
            raise InvalidParams("commitment must be a non-zero bytes32")
        job.commitments[provider] = bytes(commitment)
        if len(job.commitments) == 2:
            job.state = JobState.COMMITTED

    def reveal(self, job_id: int, provider: Address, answer_hash: bytes, salt: bytes) -> None:
        job = self._job(job_id)
        self._require_cheap(job, provider)
        if job.state is JobState.OPEN:
            # A lone committer may reveal once commits are closed; earlier would leak its answer.
            if self.now() < job.commit_deadline:
                raise TooEarly("reveal opens when both committed or the commit deadline passed")
        elif job.state is not JobState.COMMITTED:
            raise InvalidState(f"reveal needs Open or Committed, job is {job.state.name}")
        if self.now() >= job.reveal_deadline:
            raise DeadlinePassed("reveal deadline passed")
        if provider not in job.commitments:
            raise InvalidState("provider did not commit")
        if provider in job.reveals:
            raise AlreadyRevealed("provider already revealed")
        if len(answer_hash) != 32 or len(salt) != 32 or answer_hash == ZERO32:
            raise InvalidParams("answer_hash must be a non-zero bytes32 and salt a bytes32")
        expected = make_commitment(self.chain_id, self.evaluator_address, job_id, provider, answer_hash, salt)
        if expected != job.commitments[provider]:
            raise BadReveal("reveal does not match the commitment")
        job.reveals[provider] = bytes(answer_hash)
        if len(job.reveals) == 2:
            job.state = JobState.REVEALED

    def escalate(self, job_id: int) -> None:
        """Anyone may call. Allowed on a revealed mismatch, or once a reveal is missing at the deadline."""
        job = self._job(job_id)
        if job.state is JobState.REVEALED:
            if job.reveals[job.provider_a] == job.reveals[job.provider_b]:
                raise InvalidState("hashes are equal: settle instead")
        elif job.state in (JobState.OPEN, JobState.COMMITTED):
            if self.now() < job.reveal_deadline:
                raise TooEarly("a missing reveal escalates only at the reveal deadline")
        else:
            raise InvalidState(f"cannot escalate a job that is {job.state.name}")
        job.state = JobState.ESCALATED

    def submit_trusted(self, job_id: int, trusted: Address, answer_hash: bytes) -> None:
        job = self._job(job_id)
        if trusted != job.trusted:
            raise NotParticipant("only the job's trusted provider may submit")
        if job.state is not JobState.ESCALATED:
            raise InvalidState(f"trusted answer needs Escalated, job is {job.state.name}")
        if job.trusted_hash is not None:
            raise AlreadyRevealed("trusted answer already submitted")
        if self.now() >= job.trusted_deadline:
            raise DeadlinePassed("trusted deadline passed")
        if len(answer_hash) != 32 or answer_hash == ZERO32:
            raise InvalidParams("answer_hash must be a non-zero bytes32")
        job.trusted_hash = bytes(answer_hash)

    def settle(self, job_id: int) -> Job:
        """Anyone may call. The only place money leaves escrow; ends in Passed, Resolved or Refunded."""
        job = self._job(job_id)
        cheap = (job.provider_a, job.provider_b)
        recorded: tuple[Address, ...] = cheap
        if job.state is JobState.REVEALED:
            if job.reveals[job.provider_a] != job.reveals[job.provider_b]:
                raise InvalidState("hashes differ: escalate instead")
            job.final_hash, end, winners = job.reveals[job.provider_a], JobState.PASSED, list(cheap)
        elif job.state is JobState.ESCALATED:
            if job.trusted_hash is not None:
                job.final_hash, end = job.trusted_hash, JobState.RESOLVED
                winners = [p for p in cheap if job.reveals.get(p) == job.final_hash] + [job.trusted]
                recorded = (*cheap, job.trusted)
            elif self.now() >= job.trusted_deadline:
                end, winners = JobState.REFUNDED, []
                # Nobody could judge a cheap provider that did reveal: it gets no record at all.
                recorded = (*(p for p in cheap if p not in job.reveals), job.trusted)
            else:
                raise TooEarly("trusted provider may still answer")
        elif job.state in TERMINAL:
            raise InvalidState(f"job already settled as {job.state.name}")
        else:
            raise InvalidState(f"cannot settle a job that is {job.state.name}")

        for provider in winners:
            price = job.price_of(provider)
            half = half_fee(price, job.fee_bps)  # floor, per payment, on the snapshotted fee
            job.charges[provider] = price + half
            job.payouts[provider] = price - half
            job.fee += 2 * half
            self._credit(provider, price - half)
        self._credit(self.treasury, job.fee)
        job.refund = job.budget - sum(job.charges.values())
        self._credit(job.caller, job.refund)
        self.escrow -= job.budget
        job.state = end
        for provider in recorded:
            matched = provider in winners
            stats = self._stats[(provider, job.task_class)]
            stats[0] += 1
            stats[1] += int(matched)
            paid = job.price_of(provider) if matched else 0
            self._outcomes.setdefault(job_id, []).append(
                Outcome(job_id, provider, job.task_class, paid, matched)
            )
        return copy.deepcopy(job)

    # ---- reads -----------------------------------------------------------------------

    def get_job(self, job_id: int) -> Job:
        return copy.deepcopy(self._job(job_id))

    def outcomes(self, job_id: int) -> list[Outcome]:
        self._job(job_id)
        return list(self._outcomes.get(job_id, []))

    def total_supply(self) -> int:
        return sum(self._balances.values()) + self.escrow

    # ---- helpers ---------------------------------------------------------------------

    def _job(self, job_id: int) -> Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise UnknownJob(f"no job {job_id}") from None

    @staticmethod
    def _require_cheap(job: Job, provider: Address) -> None:
        if provider not in (job.provider_a, job.provider_b):
            raise NotParticipant("only providerA or providerB may commit and reveal")

    def _credit(self, account: Address, amount: int) -> None:
        self._balances[account] = self._balances.get(account, 0) + amount
