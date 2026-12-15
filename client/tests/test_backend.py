from __future__ import annotations

import random

import pytest
from conftest import (
    BUDGET,
    CALLER,
    CHAIN_ID,
    CLASS,
    EVALUATOR,
    NO_CAP,
    OUTSIDER,
    PRICE_A,
    PRICE_B,
    PRICE_T,
    SALT_A,
    SALT_B,
    SPEC,
    START_BALANCE,
    TREASURY,
    TRUSTED,
    A,
    B,
    World,
    half,
    make_world,
)  # fmt: skip

from vw_client import model as m
from vw_client.backend import MemoryBackend
from vw_client.canonical import answer_hash, commitment
from vw_client.clock import ManualClock
from vw_client.model import JobState

ALL_IN = PRICE_A + half(PRICE_A) + PRICE_B + half(PRICE_B) + PRICE_T + half(PRICE_T)


# ---- open ----------------------------------------------------------------------------


def test_open_escrows_budget_and_snapshots_prices_and_fee(world: World) -> None:
    job_id = world.open()
    job = world.backend.get_job(job_id)
    assert job_id == 1 and job.state is JobState.OPEN
    assert world.backend.balance_of(CALLER) == START_BALANCE - BUDGET and world.backend.escrow == BUDGET
    assert (job.price_a, job.price_b, job.price_trusted, job.fee_bps) == (PRICE_A, PRICE_B, PRICE_T, 250)
    assert job.trusted_deadline == world.reveal_deadline + 500
    world.backend.set_price(A, CLASS, 1)  # later price and fee changes do not touch the open job
    world.backend.set_fee_bps(2_000)
    world.both(job_id, "x", "x")
    settled = world.backend.settle(job_id)
    assert settled.charges[A] == PRICE_A + half(PRICE_A, 250) and settled.payouts[A] == PRICE_A - half(PRICE_A, 250)
    assert world.open() == 2 and world.backend.get_job(2).fee_bps == 2_000


def test_open_budget_boundary_includes_the_callers_fee_half(world: World) -> None:
    assert ALL_IN == 122_000 + 125 + 150 + 1_250
    with pytest.raises(m.BudgetTooSmall):
        world.open(budget=ALL_IN - 1)
    with pytest.raises(m.BudgetTooSmall):
        world.open(budget=PRICE_A + PRICE_B + PRICE_T)  # bare prices are no longer enough
    assert world.backend.escrow == 0
    world.open(budget=ALL_IN)


def test_price_protection(world: World) -> None:
    world.open(caps=(PRICE_A, PRICE_B, PRICE_T))  # a price equal to its maximum is accepted
    for caps in ((PRICE_A - 1, NO_CAP, NO_CAP), (NO_CAP, PRICE_B - 1, NO_CAP), (NO_CAP, NO_CAP, PRICE_T - 1)):
        with pytest.raises(m.PriceTooHigh):
            world.open(caps=caps)
    world.backend.set_price(B, CLASS, PRICE_B + 1)  # provider raises its price after the caller ranked it
    with pytest.raises(m.PriceTooHigh):
        world.open(caps=(PRICE_A, PRICE_B, PRICE_T))
    assert world.backend.escrow == BUDGET  # only the first job was opened


def test_open_rejects_bad_params(world: World) -> None:
    b, cd, rd, caps = world.backend, world.commit_deadline, world.reveal_deadline, (NO_CAP, NO_CAP, NO_CAP)
    with pytest.raises(m.InvalidParams):
        b.open_job(CALLER, A, A, TRUSTED, CLASS, SPEC, BUDGET, cd, rd, *caps)
    with pytest.raises(m.InvalidParams):
        b.open_job(CALLER, A, B, A, CLASS, SPEC, BUDGET, cd, rd, *caps)
    with pytest.raises(m.InvalidParams):
        b.open_job(CALLER, A, B, TRUSTED, CLASS, SPEC, BUDGET, world.clock.now(), rd, *caps)
    with pytest.raises(m.InvalidParams):
        b.open_job(CALLER, A, B, TRUSTED, CLASS, SPEC, BUDGET, cd, cd, *caps)  # reveal not after commit
    with pytest.raises(m.InvalidParams):
        b.open_job(CALLER, A, B, TRUSTED, b"short", SPEC, BUDGET, cd, rd, *caps)
    with pytest.raises(m.PriceNotSet):
        b.open_job(CALLER, A, OUTSIDER, TRUSTED, CLASS, SPEC, BUDGET, cd, rd, *caps)
    with pytest.raises(m.InsufficientBalance):
        b.open_job(OUTSIDER, A, B, TRUSTED, CLASS, SPEC, BUDGET, cd, rd, *caps)
    with pytest.raises(m.UnknownJob):
        b.get_job(99)


# ---- commit --------------------------------------------------------------------------


def test_commit_rules(world: World) -> None:
    job_id = world.open()
    with pytest.raises(m.NotParticipant):
        world.commit(job_id, OUTSIDER, "x", SALT_A)
    with pytest.raises(m.NotParticipant):
        world.commit(job_id, TRUSTED, "x", SALT_A)
    with pytest.raises(m.InvalidParams):
        world.backend.commit(job_id, A, bytes(32))
    world.commit(job_id, A, "x", SALT_A)
    assert world.backend.get_job(job_id).state is JobState.OPEN
    with pytest.raises(m.AlreadyCommitted):
        world.commit(job_id, A, "y", SALT_A)
    world.commit(job_id, B, "x", SALT_B)
    assert world.backend.get_job(job_id).state is JobState.COMMITTED


def test_late_commit_rejected(world: World) -> None:
    job_id = world.open()
    world.clock.wait_until(world.commit_deadline - 1)
    world.commit(job_id, A, "x", SALT_A)  # last valid second
    world.clock.wait_until(world.commit_deadline)
    with pytest.raises(m.DeadlinePassed):
        world.commit(job_id, B, "x", SALT_B)


# ---- reveal --------------------------------------------------------------------------


def test_reveal_before_both_committed_is_too_early(world: World) -> None:
    job_id = world.open()
    world.commit(job_id, A, "x", SALT_A)
    with pytest.raises(m.TooEarly):
        world.reveal(job_id, A, "x", SALT_A)


def test_bad_salt_and_bad_answer_rejected(world: World) -> None:
    job_id = world.open()
    world.commit(job_id, A, "x", SALT_A)
    world.commit(job_id, B, "x", SALT_B)
    with pytest.raises(m.BadReveal):
        world.reveal(job_id, A, "x", SALT_B)
    with pytest.raises(m.BadReveal):
        world.reveal(job_id, A, "y", SALT_A)
    with pytest.raises(m.NotParticipant):
        world.reveal(job_id, OUTSIDER, "x", SALT_A)
    world.reveal(job_id, A, "x", SALT_A)
    with pytest.raises(m.AlreadyRevealed):
        world.reveal(job_id, A, "x", SALT_A)


def test_copied_commitment_cannot_be_revealed(world: World) -> None:
    """A copies B's commitment bytes. The commitment binds B's address, so A can never open it."""
    job_id = world.open()
    world.commit(job_id, B, "x", SALT_B)
    stolen = world.backend.get_job(job_id).commitments[B]
    world.backend.commit(job_id, A, stolen)  # not rejected here: rejecting would let A grief B by front-running
    world.reveal(job_id, B, "x", SALT_B)
    with pytest.raises(m.BadReveal):
        world.reveal(job_id, A, "x", SALT_B)
    world.clock.wait_until(world.reveal_deadline)
    world.backend.escalate(job_id)
    world.backend.submit_trusted(job_id, TRUSTED, answer_hash("x"))
    job = world.backend.settle(job_id)
    assert A not in job.payouts and job.payouts[B] == PRICE_B - half(PRICE_B)
    assert world.stats(A) == (1, 0) and world.stats(B) == (1, 1)


@pytest.mark.parametrize(
    "foreign",
    [
        lambda job: commitment(CHAIN_ID, EVALUATOR, job + 1, A, answer_hash("x"), SALT_A),  # another job
        lambda job: commitment(CHAIN_ID + 1, EVALUATOR, job, A, answer_hash("x"), SALT_A),  # another chain
        lambda job: commitment(CHAIN_ID, OUTSIDER, job, A, answer_hash("x"), SALT_A),  # another evaluator
    ],
)
def test_commitment_made_for_another_context_fails(world: World, foreign) -> None:  # type: ignore[no-untyped-def]
    job_id = world.open()
    world.backend.commit(job_id, A, foreign(job_id))
    world.commit(job_id, B, "x", SALT_B)
    with pytest.raises(m.BadReveal):
        world.reveal(job_id, A, "x", SALT_A)


def test_late_reveal_rejected(world: World) -> None:
    job_id = world.open()
    world.commit(job_id, A, "x", SALT_A)
    world.commit(job_id, B, "x", SALT_B)
    world.clock.wait_until(world.reveal_deadline)
    with pytest.raises(m.DeadlinePassed):
        world.reveal(job_id, A, "x", SALT_A)


# ---- passed --------------------------------------------------------------------------


def test_passed_pays_both_and_refunds_rest(world: World) -> None:
    job_id = world.open()
    world.both(job_id, "  **Hello   World**\n", "Hello World")
    assert world.backend.get_job(job_id).state is JobState.REVEALED
    with pytest.raises(m.InvalidState):
        world.backend.escalate(job_id)
    with pytest.raises(m.InvalidState):
        world.backend.submit_trusted(job_id, TRUSTED, answer_hash("Hello World"))
    job = world.backend.settle(job_id)
    b = world.backend
    charged = PRICE_A + half(PRICE_A) + PRICE_B + half(PRICE_B)
    assert job.state is JobState.PASSED and job.final_hash == answer_hash("Hello World")
    assert job.charges == {A: PRICE_A + half(PRICE_A), B: PRICE_B + half(PRICE_B)}
    assert b.balance_of(A) == PRICE_A - half(PRICE_A) and b.balance_of(B) == PRICE_B - half(PRICE_B)
    assert b.balance_of(TRUSTED) == 0
    assert b.balance_of(TREASURY) == job.fee == 2 * half(PRICE_A) + 2 * half(PRICE_B)
    assert job.refund == BUDGET - charged and b.escrow == 0
    assert b.balance_of(CALLER) == START_BALANCE - charged
    assert world.stats(A) == (1, 1) and world.stats(B) == (1, 1) and world.stats(TRUSTED) == (0, 0)
    assert b.outcomes(job_id) == [
        m.Outcome(job_id, A, CLASS, PRICE_A, True),
        m.Outcome(job_id, B, CLASS, PRICE_B, True),
    ]
    with pytest.raises(m.InvalidState):
        b.settle(job_id)
    with pytest.raises(m.InvalidState):
        world.commit(job_id, A, "x", SALT_A)


# ---- escalated -----------------------------------------------------------------------


def test_mismatch_escalates_and_pays_the_matching_side(world: World) -> None:
    job_id = world.open()
    world.both(job_id, "41", "42")
    with pytest.raises(m.InvalidState):
        world.backend.settle(job_id)
    world.backend.escalate(job_id)  # allowed before the reveal deadline: both reveals are in
    assert world.backend.get_job(job_id).state is JobState.ESCALATED
    with pytest.raises(m.TooEarly):
        world.backend.settle(job_id)
    with pytest.raises(m.NotParticipant):
        world.backend.submit_trusted(job_id, A, answer_hash("41"))
    world.backend.submit_trusted(job_id, TRUSTED, answer_hash("42"))
    with pytest.raises(m.AlreadyRevealed):
        world.backend.submit_trusted(job_id, TRUSTED, answer_hash("41"))
    job = world.backend.settle(job_id)
    b = world.backend
    assert job.state is JobState.RESOLVED and job.final_hash == answer_hash("42")
    assert b.balance_of(A) == 0 and b.balance_of(B) == PRICE_B - half(PRICE_B)
    assert b.balance_of(TRUSTED) == PRICE_T - half(PRICE_T)
    assert b.balance_of(TREASURY) == 2 * half(PRICE_B) + 2 * half(PRICE_T)
    assert job.refund == BUDGET - (PRICE_B + half(PRICE_B)) - (PRICE_T + half(PRICE_T))
    assert world.stats(A) == (1, 0) and world.stats(B) == (1, 1) and world.stats(TRUSTED) == (1, 1)
    assert m.Outcome(job_id, A, CLASS, 0, False) in b.outcomes(job_id)
    assert m.Outcome(job_id, TRUSTED, CLASS, PRICE_T, True) in b.outcomes(job_id)


def test_trusted_matches_neither(world: World) -> None:
    job_id = world.open()
    world.both(job_id, "41", "42")
    world.backend.escalate(job_id)
    world.backend.submit_trusted(job_id, TRUSTED, answer_hash("43"))
    job = world.backend.settle(job_id)
    assert job.payouts == {TRUSTED: PRICE_T - half(PRICE_T)}
    assert job.refund == BUDGET - PRICE_T - half(PRICE_T)
    assert world.stats(A) == (1, 0) and world.stats(B) == (1, 0)


def test_missing_reveal_escalates_only_at_deadline(world: World) -> None:
    """B commits but never reveals: paid nothing even though its hidden answer was right."""
    job_id = world.open()
    world.commit(job_id, A, "42", SALT_A)
    world.commit(job_id, B, "42", SALT_B)
    world.reveal(job_id, A, "42", SALT_A)
    with pytest.raises(m.TooEarly):
        world.backend.escalate(job_id)
    world.clock.wait_until(world.reveal_deadline)
    world.backend.escalate(job_id)
    with pytest.raises(m.InvalidState):
        world.reveal(job_id, B, "42", SALT_B)
    world.backend.submit_trusted(job_id, TRUSTED, answer_hash("42"))
    job = world.backend.settle(job_id)
    assert set(job.payouts) == {A, TRUSTED}
    assert world.backend.balance_of(B) == 0 and world.stats(B) == (1, 0)


def test_lone_committer_reveals_after_commit_deadline(world: World) -> None:
    job_id = world.open()
    world.commit(job_id, A, "42", SALT_A)
    world.clock.wait_until(world.commit_deadline)
    world.reveal(job_id, A, "42", SALT_A)
    assert world.backend.get_job(job_id).state is JobState.OPEN
    world.clock.wait_until(world.reveal_deadline)
    world.backend.escalate(job_id)
    world.backend.submit_trusted(job_id, TRUSTED, answer_hash("42"))
    assert set(world.backend.settle(job_id).payouts) == {A, TRUSTED}


def test_nobody_delivers_full_refund(world: World) -> None:
    job_id = world.open()
    with pytest.raises(m.InvalidState):
        world.backend.settle(job_id)
    world.clock.wait_until(world.reveal_deadline)
    world.backend.escalate(job_id)
    with pytest.raises(m.TooEarly):
        world.backend.settle(job_id)
    world.clock.wait_until(world.reveal_deadline + 500)
    with pytest.raises(m.DeadlinePassed):
        world.backend.submit_trusted(job_id, TRUSTED, answer_hash("42"))
    job = world.backend.settle(job_id)
    b = world.backend
    assert job.state is JobState.REFUNDED and job.refund == BUDGET and job.fee == 0
    assert job.payouts == {} and job.charges == {} and job.final_hash is None
    assert b.balance_of(CALLER) == START_BALANCE and b.balance_of(TREASURY) == 0 and b.escrow == 0
    assert world.stats(A) == (1, 0) and world.stats(B) == (1, 0) and world.stats(TRUSTED) == (1, 0)


def test_refund_leaves_no_record_for_a_provider_that_revealed(world: World) -> None:
    """v0.1: on Refunded nobody could judge a revealed answer, so the revealer gets no record."""
    job_id = world.open()
    world.commit(job_id, A, "41", SALT_A)
    world.commit(job_id, B, "42", SALT_B)
    world.reveal(job_id, A, "41", SALT_A)  # B committed but never reveals
    world.clock.wait_until(world.reveal_deadline)
    world.backend.escalate(job_id)
    world.clock.wait_until(world.reveal_deadline + 500)
    job = world.backend.settle(job_id)
    assert job.state is JobState.REFUNDED and job.refund == BUDGET
    assert world.stats(A) == (0, 0) and world.stats(B) == (1, 0) and world.stats(TRUSTED) == (1, 0)
    assert world.backend.outcomes(job_id) == [
        m.Outcome(job_id, B, CLASS, 0, False),
        m.Outcome(job_id, TRUSTED, CLASS, 0, False),
    ]


def test_refund_after_mismatch_records_only_the_trusted_timeout(world: World) -> None:
    job_id = world.open()
    world.both(job_id, "41", "42")
    world.backend.escalate(job_id)
    world.clock.wait_until(world.reveal_deadline + 500)
    job = world.backend.settle(job_id)
    assert job.state is JobState.REFUNDED and job.refund == BUDGET
    assert world.stats(A) == (0, 0) and world.stats(B) == (0, 0) and world.stats(TRUSTED) == (1, 0)


# ---- fees and conservation -----------------------------------------------------------


def test_fee_bounds() -> None:
    kwargs = {"chain_id": CHAIN_ID, "evaluator_address": EVALUATOR}
    with pytest.raises(m.InvalidParams):
        MemoryBackend(TREASURY, 2_001, ManualClock(), **kwargs)  # type: ignore[arg-type]
    with pytest.raises(m.InvalidParams):
        MemoryBackend(TREASURY, -1, ManualClock(), **kwargs)  # type: ignore[arg-type]
    for bps, kept in ((0, 0), (2_000, (PRICE_A + PRICE_B) // 5)):
        world = make_world(fee_bps=bps)
        job_id = world.open()
        world.both(job_id, "x", "x")
        assert world.backend.settle(job_id).fee == kept == world.backend.balance_of(TREASURY)
    with pytest.raises(m.InvalidParams):
        world.backend.set_fee_bps(2_001)


def test_fee_halves_floor_per_payment() -> None:
    world = make_world(fee_bps=333, prices=(101, 199, 1_000))
    job_id = world.open()
    world.both(job_id, "x", "x")
    job = world.backend.settle(job_id)
    assert (101 * 333 // 20_000, 199 * 333 // 20_000) == (1, 3)
    assert job.charges == {A: 102, B: 202} and job.payouts == {A: 100, B: 196}
    assert job.fee == 2 * 1 + 2 * 3  # the treasury always receives an even amount per payment


def test_conservation_property() -> None:
    """caller charges + refund == budget, and provider receipts + treasury == caller charges, on every path."""
    rng = random.Random(20261215)
    seen: set[JobState] = set()
    for _ in range(600):
        prices = (rng.randint(1, 500_000), rng.randint(1, 500_000), rng.randint(1, 2_000_000))
        bps = rng.choice([0, 1, 30, 250, 333, 1_999, 2_000])
        world = make_world(fee_bps=bps, prices=prices)
        b = world.backend
        supply = b.total_supply()
        needed = sum(p + half(p, bps) for p in prices)
        with pytest.raises(m.BudgetTooSmall):
            world.open(needed - 1)
        budget = needed + rng.randint(0, 100_000)
        job_id = world.open(budget)
        answers = {A: rng.choice(["x", "y", None, "silent"]), B: rng.choice(["x", "y", None, "silent"])}
        salts = {A: SALT_A, B: SALT_B}
        for p, ans in answers.items():
            if ans is not None:
                world.commit(job_id, p, "x" if ans == "silent" else ans, salts[p])
        world.clock.wait_until(world.commit_deadline)
        for p, ans in answers.items():
            if ans in ("x", "y"):
                world.reveal(job_id, p, ans, salts[p])
        if b.get_job(job_id).state is JobState.REVEALED and answers[A] == answers[B]:
            job = b.settle(job_id)
        else:
            world.clock.wait_until(world.reveal_deadline)
            b.escalate(job_id)
            trusted_answer = rng.choice(["x", "y", "z", None])
            if trusted_answer is None:
                world.clock.wait_until(world.reveal_deadline + 500)
            else:
                b.submit_trusted(job_id, TRUSTED, answer_hash(trusted_answer))
            job = b.settle(job_id)
        seen.add(job.state)
        charged = sum(job.charges.values())
        assert charged + job.refund == budget
        assert sum(job.payouts.values()) + job.fee == charged
        assert set(job.charges) == set(job.payouts)
        for provider, charge in job.charges.items():
            price = job.price_of(provider)
            assert charge == price + half(price, bps) and job.payouts[provider] == price - half(price, bps)
            assert b.balance_of(provider) == job.payouts[provider]
        assert job.refund >= 0 and b.escrow == 0 and b.total_supply() == supply
        assert b.balance_of(TREASURY) == job.fee and job.fee % 2 == 0
        assert b.balance_of(CALLER) == START_BALANCE - charged
        assert sum(o.paid for o in b.outcomes(job_id)) == sum(job.price_of(p) for p in job.charges)
    assert seen == {JobState.PASSED, JobState.RESOLVED, JobState.REFUNDED}
