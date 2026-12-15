"""Run one job end to end: rank, pair, open, commit, reveal, escalate if needed, settle."""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass, replace

from .backend import Backend
from .canonical import answer_hash, canonical, commitment, keccak256
from .model import Address, BackendError, Job, JobState, all_in
from .provider import Provider, ProviderAnswer
from .ranking import select_pair
from .selection import PairHistory, PairingPolicy, select_pair_by_agreement


class JobError(Exception):
    """run_job was called with inputs it cannot use."""


@dataclass(frozen=True)
class ProviderCall:
    """What one provider did when asked. `answer` is None when it raised or its canonical answer was empty."""

    provider: Address
    role: str  # "cheap" or "trusted"
    answer: str | None  # the text as returned, before canonicalisation
    cost_nano: int  # as reported by the provider through ProviderAnswer; 0 when it reported none
    error: Exception | None  # the exception the provider raised, kept so the caller can tell why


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
    calls: tuple[ProviderCall, ...] = ()  # every provider call the job made, in order
    superseded_job_id: int | None = None  # three rungs only: the first job, left to lapse unsettled

    @property
    def agreed(self) -> bool:
        return self.state is JobState.PASSED


def _solve(provider: Provider, address: Address, role: str, task_prompt: str) -> ProviderCall:
    """A provider that raises or returns an empty canonical answer counts as a missing answer.

    The exception is not lost: it is on the returned call, and so in `JobResult.calls`.
    """
    try:
        reply = provider.solve(task_prompt)
    except Exception as error:  # noqa: BLE001 - provider code is untrusted; any failure is a missing answer
        return ProviderCall(address, role, None, 0, error)
    text, cost = (reply.text, reply.cost_nano) if isinstance(reply, ProviderAnswer) else (reply, 0)
    if not isinstance(text, str) or not canonical(text):
        return ProviderCall(address, role, None, cost, None)
    return ProviderCall(address, role, text, cost, None)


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
    history: PairHistory | None = None,
    policy: PairingPolicy | None = None,
    reputation: Mapping[Address, tuple[int, int]] | None = None,
    record: bool = True,
    families: Mapping[Address, str] | None = None,
    middle_address: Address | None = None,
) -> JobResult:
    """Raises NotEnoughProviders (nothing opened) if no pair of ranked providers can be used.

    `rng` drives the pairing and the salts; pass `random.SystemRandom()` outside tests.

    Without `history` the pair is chosen by the SPEC section 5 rule (random pair of the top three).
    With a `PairHistory` it is chosen by `select_pair_by_agreement` under `policy`, and the settled
    job is added to the history. A provider that raises is a missing answer, as before; the
    exception and each call's reported cost are in `JobResult.calls`.

    `reputation` maps a provider to the (jobs, passes) to select with, in place of the backend's
    own record; a provider it does not name counts as (0, 0). Prices still come from the backend.
    `record=False` leaves `history` untouched. Together they let a caller select from statistics it
    curates itself (for example ones that exclude untrusted traffic) and decide separately whether a
    job may add to them.

    `families` (agreement pairing only) restricts the pair to two different vendor families.

    `middle_address` turns the two rungs into three. The job is opened with the middle provider in
    the trusted role. If the two low-cost answers disagree, the middle provider is asked, and its
    answer is submitted only if it equals one of the two low-cost answers. If it equals neither (or
    there is none), that job is left to lapse (it refunds in full at its trusted deadline) and a
    second job is opened with the same pair and `trusted_address` in the trusted role; the low-cost
    providers are not asked again, their answers are committed and revealed anew. Every job is an
    ordinary two-low-cost-plus-one-trusted job, so nothing changes for the backend. The result is
    the job that produced the answer; `superseded_job_id` names the lapsed one.
    """
    if trusted_address not in providers_by_address:
        raise JobError("trusted_address has no entry in providers_by_address")
    if middle_address is not None and (middle_address not in providers_by_address or middle_address == trusted_address):
        raise JobError("middle_address needs its own entry in providers_by_address")
    fee_bps = backend.fee_bps
    trusted_price = backend.price_of(trusted_address, task_class)
    reserved = all_in(trusted_price, fee_bps)
    outside = [trusted_address]
    if middle_address is not None:
        reserved = max(reserved, all_in(backend.price_of(middle_address, task_class), fee_bps))
        outside.append(middle_address)
    records = [r for r in backend.provider_records(task_class) if r.address in providers_by_address]
    if reputation is not None:
        records = [
            replace(r, jobs=reputation.get(r.address, (0, 0))[0], passes=reputation.get(r.address, (0, 0))[1])
            for r in records
        ]
    max_total_cost = budget - reserved
    if history is None:
        first, second = select_pair(
            records, task_class, budget, rng, fee_bps, max_total_cost=max_total_cost, exclude=outside
        )
    else:
        first, second = select_pair_by_agreement(
            records, history, task_class, budget, rng, fee_bps,
            trusted_cost=reserved, max_total_cost=max_total_cost,
            exclude=outside, policy=policy or PairingPolicy(), families=families,
        )  # fmt: skip
    pair = (first.address, second.address)
    spec_hash = keccak256(task_prompt.encode("utf-8"))
    chain_id, evaluator = backend.chain_id, backend.evaluator_address
    calls: list[ProviderCall] = []
    answers: dict[Address, str] = {}
    for address in pair:
        calls.append(_solve(providers_by_address[address], address, "cheap", task_prompt))
        if calls[-1].answer is not None:
            answers[address] = calls[-1].answer

    def attempt(judge: Address, only_if_matching: bool) -> tuple[int, Job, str | None, bool]:
        """One job with `judge` in the trusted role: (job id, settled job, answer text, agreed)."""
        commit_deadline = backend.now() + commit_window
        reveal_deadline = commit_deadline + reveal_window
        # Price protection: the prices the pair was ranked with are the most the caller will accept.
        job_id = backend.open_job(
            caller, pair[0], pair[1], judge, task_class, spec_hash, budget,
            commit_deadline, reveal_deadline, first.price, second.price, backend.price_of(judge, task_class),
        )  # fmt: skip
        sealed: dict[Address, tuple[str, bytes, bytes]] = {}
        for address in pair:
            if address not in answers:
                continue
            digest, salt = answer_hash(answers[address]), rng.randbytes(32)
            try:
                backend.commit(job_id, address, commitment(chain_id, evaluator, job_id, address, digest, salt))
            except BackendError:
                continue  # for example the provider was too slow: same as a missing answer
            sealed[address] = (answers[address], digest, salt)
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
            calls.append(_solve(providers_by_address[judge], judge, "trusted", task_prompt))
            answer_text = calls[-1].answer
            if answer_text is not None and only_if_matching and answer_hash(answer_text) not in revealed.values():
                answer_text = None  # the middle provider decides only when it sides with a low-cost answer
            if answer_text is not None:
                try:
                    backend.submit_trusted(job_id, judge, answer_hash(answer_text))
                except BackendError:
                    answer_text = None
            if answer_text is None:
                backend.wait_until(job.trusted_deadline)
        return job_id, backend.settle(job_id), answer_text, agreed

    superseded: int | None = None
    if middle_address is None:
        job_id, final, answer_text, agreed = attempt(trusted_address, False)
    else:
        job_id, final, answer_text, agreed = attempt(middle_address, True)
        if not agreed and answer_text is None:
            superseded = job_id
            job_id, final, answer_text, agreed = attempt(trusted_address, False)
    if history is not None and record:
        history.observe(task_class, pair[0], pair[1], agreed)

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
        calls=tuple(calls),
        superseded_job_id=superseded,
    )
