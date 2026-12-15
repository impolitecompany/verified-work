"""Run one job end to end: rank, pair, open, commit, reveal, escalate if needed, settle."""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass

from .backend import Backend
from .canonical import answer_hash, canonical, commitment, keccak256
from .model import Address, BackendError, JobState, all_in
from .provider import Provider
from .ranking import select_pair


class JobError(Exception):
    """run_job was called with inputs it cannot use."""


@dataclass(frozen=True)
class JobResult:
    job_id: int
    state: JobState
    answer: str | None  # canonical final answer; None when the job was refunded
    answer_hash: bytes | None
    escalated: bool
    provider_a: Address
    provider_b: Address
    charges: dict[Address, int]  # what the caller was charged per paid provider (price + half fee)
    payments: dict[Address, int]  # what each paid provider received (price - half fee)
    fee: int  # total kept by the treasury
    refund: int  # returned to the caller

    @property
    def agreed(self) -> bool:
        return self.state is JobState.PASSED


def _solve(provider: Provider, task_prompt: str) -> str | None:
    """A provider that raises or returns an empty canonical answer counts as a missing answer."""
    try:
        answer = provider.solve(task_prompt)
    except Exception:  # noqa: BLE001 - provider code is untrusted; any failure is a missing answer
        return None
    if not isinstance(answer, str) or not canonical(answer):
        return None
    return answer


def run_job(
    backend: Backend,
    caller: Address,
    task_prompt: str,
    task_class: bytes,
    budget: int,
    providers_by_address: Mapping[Address, Provider],
    trusted_address: Address,
    rng: random.Random,
    *,
    commit_window: int = 300,
    reveal_window: int = 300,
) -> JobResult:
    """Raises NotEnoughProviders (nothing opened) if no pair of ranked providers can be used.

    `rng` drives the pairing and the salts; pass `random.SystemRandom()` outside tests.
    """
    if trusted_address not in providers_by_address:
        raise JobError("trusted_address has no entry in providers_by_address")
    fee_bps = backend.fee_bps
    trusted_price = backend.price_of(trusted_address, task_class)
    records = [r for r in backend.provider_records(task_class) if r.address in providers_by_address]
    first, second = select_pair(
        records,
        task_class,
        budget,
        rng,
        fee_bps,
        max_total_cost=budget - all_in(trusted_price, fee_bps),
        exclude=(trusted_address,),
    )
    pair = (first.address, second.address)

    commit_deadline = backend.now() + commit_window
    reveal_deadline = commit_deadline + reveal_window
    spec_hash = keccak256(task_prompt.encode("utf-8"))
    # Price protection: the prices the pair was ranked with are the most the caller will accept.
    job_id = backend.open_job(
        caller, pair[0], pair[1], trusted_address, task_class, spec_hash, budget,
        commit_deadline, reveal_deadline, first.price, second.price, trusted_price,
    )  # fmt: skip
    chain_id, evaluator = backend.chain_id, backend.evaluator_address

    sealed: dict[Address, tuple[str, bytes, bytes]] = {}
    for address in pair:
        answer = _solve(providers_by_address[address], task_prompt)
        if answer is None:
            continue
        digest, salt = answer_hash(answer), rng.randbytes(32)
        try:
            backend.commit(job_id, address, commitment(chain_id, evaluator, job_id, address, digest, salt))
        except BackendError:
            continue  # for example the provider was too slow: same as a missing answer
        sealed[address] = (answer, digest, salt)

    if len(sealed) == 1:
        backend.wait_until(commit_deadline)  # a lone committer can only reveal once commits close
    for address, (_, digest, salt) in sealed.items():
        try:
            backend.reveal(job_id, address, digest, salt)
        except BackendError:
            pass

    job = backend.get_job(job_id)
    revealed = job.reveals
    agreed = job.state is JobState.REVEALED and revealed[pair[0]] == revealed[pair[1]]
    answer_text: str | None = None
    if agreed:
        answer_text = sealed[pair[0]][0]
    else:
        if len(revealed) < 2:  # a mismatch escalates at once; only a missing reveal waits for the deadline
            backend.wait_until(reveal_deadline)
        backend.escalate(job_id)
        answer_text = _solve(providers_by_address[trusted_address], task_prompt)
        if answer_text is not None:
            try:
                backend.submit_trusted(job_id, trusted_address, answer_hash(answer_text))
            except BackendError:
                answer_text = None
        if answer_text is None:
            backend.wait_until(job.trusted_deadline)
    final = backend.settle(job_id)

    return JobResult(
        job_id=job_id,
        state=final.state,
        answer=canonical(answer_text).decode("utf-8") if answer_text is not None else None,
        answer_hash=final.final_hash,
        escalated=not agreed,
        provider_a=pair[0],
        provider_b=pair[1],
        charges=dict(final.charges),
        payments=dict(final.payouts),
        fee=final.fee,
        refund=final.refund,
    )
