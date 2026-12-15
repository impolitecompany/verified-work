from __future__ import annotations

import random

import pytest
from conftest import (
    BUDGET,
    CALLER,
    CLASS,
    PRICE_A,
    PRICE_B,
    PRICE_T,
    START_BALANCE,
    TREASURY,
    TRUSTED,
    A,
    B,
    C,
    World,
    half,
)  # fmt: skip

from vw_client.canonical import answer_hash
from vw_client.job import JobError, JobResult, run_job
from vw_client.model import BudgetTooSmall, JobState, PriceNotSet, PriceTooHigh
from vw_client.provider import Provider, ScriptedProvider
from vw_client.ranking import NotEnoughProviders

PROMPT = "What is 6 * 7?"
ALL_IN = PRICE_A + half(PRICE_A) + PRICE_B + half(PRICE_B) + PRICE_T + half(PRICE_T)


class Raising:
    def solve(self, task_prompt: str) -> str:
        raise RuntimeError("model exploded")


def net(price: int) -> int:
    return price - half(price)


def gross(price: int) -> int:
    return price + half(price)


def run(world: World, a: Provider, b: Provider, trusted: Provider, budget: int = BUDGET) -> JobResult:
    providers = {A: a, B: b, TRUSTED: trusted}
    return run_job(world.backend, CALLER, PROMPT, CLASS, budget, providers, TRUSTED, random.Random(7))


def check_conservation(world: World, result: JobResult, budget: int = BUDGET) -> None:
    charged = sum(result.charges.values())
    assert charged + result.refund == budget
    assert sum(result.payments.values()) + result.fee == charged
    assert world.backend.escrow == 0
    assert world.backend.balance_of(TREASURY) == result.fee
    assert world.backend.balance_of(CALLER) == START_BALANCE - charged


def test_happy_path_agreement(world: World) -> None:
    trusted = ScriptedProvider(default="42")
    result = run(world, ScriptedProvider(default=" **42**\n"), ScriptedProvider({PROMPT: "`42`"}), trusted)
    assert result.state is JobState.PASSED and result.agreed and not result.escalated
    assert result.answer == "42" and result.answer_hash == answer_hash("42")
    assert result.payments == {A: net(PRICE_A), B: net(PRICE_B)}
    assert result.charges == {A: gross(PRICE_A), B: gross(PRICE_B)}
    assert result.fee == 2 * half(PRICE_A) + 2 * half(PRICE_B)
    assert result.refund == BUDGET - gross(PRICE_A) - gross(PRICE_B)
    assert trusted.calls == []  # trusted provider is never asked when the cheap pair agrees
    assert world.clock.now() == 1_000  # no waiting on the happy path
    check_conservation(world, result)


def test_commitments_use_the_backends_chain_and_evaluator(world: World) -> None:
    """Reveals only verify if run_job built v0.1 commitments from backend.chain_id and evaluator_address."""
    world.backend.chain_id, world.backend.evaluator_address = 42161, bytes([0x42]) * 20
    result = run(world, ScriptedProvider(default="42"), ScriptedProvider(default="42"), ScriptedProvider())
    job = world.backend.get_job(result.job_id)
    assert result.state is JobState.PASSED and set(job.reveals) == {A, B}
    assert job.commitments[A] != job.commitments[B]


def test_mismatch_trusted_matches_one_side(world: World) -> None:
    trusted = ScriptedProvider(default="42")
    result = run(world, ScriptedProvider(default="41"), ScriptedProvider(default="42"), trusted)
    assert result.state is JobState.RESOLVED and result.escalated and not result.agreed
    assert result.answer == "42"
    assert result.payments == {B: net(PRICE_B), TRUSTED: net(PRICE_T)}
    assert result.charges == {B: gross(PRICE_B), TRUSTED: gross(PRICE_T)}
    assert world.stats(A) == (1, 0) and world.stats(B) == (1, 1)
    assert trusted.calls == [PROMPT]
    check_conservation(world, result)


def test_mismatch_trusted_matches_neither(world: World) -> None:
    result = run(world, ScriptedProvider(default="41"), ScriptedProvider(default="40"), ScriptedProvider(default="42"))
    assert result.state is JobState.RESOLVED and result.answer == "42"
    assert result.payments == {TRUSTED: net(PRICE_T)} and result.refund == BUDGET - gross(PRICE_T)
    check_conservation(world, result)


@pytest.mark.parametrize(
    "broken", [Raising(), ScriptedProvider(default=""), ScriptedProvider(default=" \n\t"), ScriptedProvider(default="**")]
)
def test_provider_failure_is_a_missing_reveal(world: World, broken: Provider) -> None:
    result = run(world, broken, ScriptedProvider(default="42"), ScriptedProvider(default="42"))
    assert result.state is JobState.RESOLVED and result.escalated and result.answer == "42"
    assert result.payments == {B: net(PRICE_B), TRUSTED: net(PRICE_T)}
    job = world.backend.get_job(result.job_id)
    assert A not in job.commitments and A not in job.reveals
    assert world.stats(A) == (1, 0)
    assert world.clock.now() >= job.reveal_deadline  # had to wait out the reveal window
    check_conservation(world, result)


def test_both_cheap_providers_fail(world: World) -> None:
    result = run(world, Raising(), Raising(), ScriptedProvider(default="42"))
    assert result.state is JobState.RESOLVED and result.answer == "42"
    assert result.payments == {TRUSTED: net(PRICE_T)}
    check_conservation(world, result)


def test_everyone_fails_refunds_with_no_answer(world: World) -> None:
    result = run(world, Raising(), ScriptedProvider(default="41"), Raising())
    assert result.state is JobState.REFUNDED and result.escalated
    assert result.answer is None and result.answer_hash is None
    assert result.payments == {} and result.charges == {} and result.fee == 0 and result.refund == BUDGET
    assert world.stats(A) == (1, 0)  # never committed: failed record
    assert world.stats(B) == (0, 0)  # revealed, nobody could judge it: no record
    assert world.stats(TRUSTED) == (1, 0)
    check_conservation(world, result)


def test_reputation_feeds_the_next_ranking(world: World) -> None:
    world.backend.set_price(C, CLASS, PRICE_A)
    providers: dict[bytes, Provider] = {
        A: ScriptedProvider(default="wrong"),
        B: ScriptedProvider(default="42"),
        C: ScriptedProvider(default="42"),
        TRUSTED: ScriptedProvider(default="42"),
    }
    rng = random.Random(3)
    for _ in range(30):
        run_job(world.backend, CALLER, PROMPT, CLASS, BUDGET, providers, TRUSTED, rng)
    jobs_a, passes_a = world.stats(A)
    assert jobs_a > 0 and passes_a == 0
    assert world.stats(B)[1] == world.stats(B)[0] and world.stats(C)[1] == world.stats(C)[0]
    assert world.stats(A)[0] + world.stats(B)[0] + world.stats(C)[0] == 60


def test_trusted_is_never_picked_as_a_cheap_provider(world: World) -> None:
    for seed in range(20):
        providers = {A: ScriptedProvider(default="1"), B: ScriptedProvider(default="1"), TRUSTED: Raising()}
        result = run_job(world.backend, CALLER, PROMPT, CLASS, BUDGET, providers, TRUSTED, random.Random(seed))
        assert {result.provider_a, result.provider_b} == {A, B}


def test_budget_must_cover_all_in_costs(world: World) -> None:
    ok = ScriptedProvider(default="42")
    with pytest.raises(NotEnoughProviders):  # bare prices fit, prices plus the caller's fee half do not
        run(world, ok, ok, ok, budget=ALL_IN - 1)
    assert world.backend.escrow == 0
    result = run(world, ok, ok, ok, budget=ALL_IN)
    assert result.state is JobState.PASSED
    check_conservation(world, result, budget=ALL_IN)


def test_price_raised_between_ranking_and_open_reverts(world: World) -> None:
    """run_job passes the prices it ranked with as maxima; a provider that front-runs with a raise fails the open."""

    class RaisesPriceOnRead:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

        def provider_records(self, task_class: bytes) -> object:
            records = world.backend.provider_records(task_class)
            world.backend.set_price(A, CLASS, PRICE_A + 1)  # lands after the caller read the records
            return records

    ok = ScriptedProvider(default="42")
    with pytest.raises(PriceTooHigh):
        run_job(RaisesPriceOnRead(world.backend), CALLER, PROMPT, CLASS, BUDGET, {A: ok, B: ok, TRUSTED: ok},  # type: ignore[arg-type]
                TRUSTED, random.Random(0))  # fmt: skip
    assert world.backend.escrow == 0 and world.backend.balance_of(CALLER) == START_BALANCE


def test_unusable_inputs_open_nothing(world: World) -> None:
    ok = ScriptedProvider(default="42")
    with pytest.raises(JobError):
        run_job(world.backend, CALLER, PROMPT, CLASS, BUDGET, {A: ok, B: ok}, TRUSTED, random.Random(0))
    with pytest.raises(NotEnoughProviders):  # only one cheap provider is known to the caller
        run_job(world.backend, CALLER, PROMPT, CLASS, BUDGET, {A: ok, TRUSTED: ok}, TRUSTED, random.Random(0))
    with pytest.raises(PriceNotSet):
        run_job(world.backend, CALLER, PROMPT, CLASS, BUDGET, {A: ok, B: ok, C: ok}, C, random.Random(0))
    assert world.backend.escrow == 0 and world.backend.balance_of(CALLER) == START_BALANCE
    with pytest.raises(BudgetTooSmall):  # the backend check itself, bypassing the client pre-check
        world.open(budget=ALL_IN - 1)
