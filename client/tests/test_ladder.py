"""The vendor-family rule in pairing and the three-rung ladder in the job runner."""

from __future__ import annotations

import random

import pytest
from conftest import BUDGET, CALLER, CLASS, PRICE_T, START_BALANCE, TRUSTED, A, B, C, D, World, half

from vw_client.canonical import answer_hash
from vw_client.job import JobError, run_job
from vw_client.model import JobState, ProviderRecord
from vw_client.provider import ScriptedProvider
from vw_client.ranking import NotEnoughProviders
from vw_client.selection import PairHistory, PairingPolicy, select_pair_by_agreement

PROMPT = "What is 6 * 7?"
MIDDLE = D
PRICE_M = 30_000


def records(*addresses: bytes) -> list[ProviderRecord]:
    return [ProviderRecord(address, CLASS, 10, 9, 1_000) for address in addresses]


def test_cross_family_rule_never_pairs_two_providers_of_one_family() -> None:
    families = {A: "openai", B: "openai", C: "google"}
    policy = PairingPolicy(explore_bps=5_000)
    for seed in range(200):
        pair = select_pair_by_agreement(
            records(A, B, C), PairHistory(), CLASS, 100_000, random.Random(seed), trusted_cost=20_000,
            policy=policy, families=families,
        )  # fmt: skip
        assert {families[p.address] for p in pair} == {"openai", "google"}
    # Without the rule the same-family pair is chosen sometimes.
    seen = {
        frozenset(p.address for p in select_pair_by_agreement(
            records(A, B, C), PairHistory(), CLASS, 100_000, random.Random(seed), trusted_cost=20_000, policy=policy,
        ))
        for seed in range(200)
    }  # fmt: skip
    assert frozenset((A, B)) in seen


def test_cross_family_rule_with_one_family_finds_no_pair() -> None:
    with pytest.raises(NotEnoughProviders):
        select_pair_by_agreement(
            records(A, B), PairHistory(), CLASS, 100_000, random.Random(1), trusted_cost=20_000,
            families={A: "openai", B: "openai"},
        )  # fmt: skip
    # A provider with no family named is a family of its own.
    pair = select_pair_by_agreement(
        records(A, B), PairHistory(), CLASS, 100_000, random.Random(1), trusted_cost=20_000, families={A: "openai"}
    )
    assert {p.address for p in pair} == {A, B}


def ladder(world: World, a: str, b: str, middle: str | None, trusted: str = "42") -> tuple:
    world.backend.set_price(MIDDLE, CLASS, PRICE_M)
    middle_provider = ScriptedProvider(default=middle) if middle is not None else ScriptedProvider({})
    providers = {
        A: ScriptedProvider(default=a), B: ScriptedProvider(default=b),
        MIDDLE: middle_provider, TRUSTED: ScriptedProvider(default=trusted),
    }  # fmt: skip
    result = run_job(
        world.backend, CALLER, PROMPT, CLASS, BUDGET, providers, TRUSTED, random.Random(7), middle_address=MIDDLE
    )
    return result, providers


def test_ladder_agreement_asks_neither_the_middle_nor_the_trusted_provider(world: World) -> None:
    result, providers = ladder(world, "42", "42", "41")
    assert result.state is JobState.PASSED and result.superseded_job_id is None
    assert providers[MIDDLE].calls == [] and providers[TRUSTED].calls == []


def test_ladder_middle_provider_decides_when_it_matches_a_low_cost_answer(world: World) -> None:
    result, providers = ladder(world, "42", "41", "42")
    assert result.state is JobState.RESOLVED and result.answer == "42" and result.superseded_job_id is None
    assert providers[TRUSTED].calls == [] and len(providers[MIDDLE].calls) == 1
    assert result.payments[MIDDLE] == PRICE_M - half(PRICE_M) and result.payments[A] > 0 and B not in result.payments
    assert TRUSTED not in result.payments


def test_ladder_escalates_to_the_trusted_provider_when_the_middle_matches_neither(world: World) -> None:
    result, providers = ladder(world, "40", "41", "39", trusted="42")
    assert result.state is JobState.RESOLVED and result.answer == "42" and result.answer_hash == answer_hash("42")
    assert result.superseded_job_id is not None and result.superseded_job_id != result.job_id
    assert len(providers[A].calls) == len(providers[B].calls) == 1  # the low-cost answers are not bought twice
    assert len(providers[MIDDLE].calls) == len(providers[TRUSTED].calls) == 1
    assert result.payments == {TRUSTED: PRICE_T - half(PRICE_T)}  # the middle provider is not paid
    lapsed = world.backend.get_job(result.superseded_job_id)
    assert lapsed.state is JobState.REFUNDED and not lapsed.payouts
    spent = START_BALANCE - world.backend.balance_of(CALLER)
    assert spent == PRICE_T + half(PRICE_T) and world.backend.escrow == 0


def test_ladder_escalates_when_the_middle_provider_has_no_answer(world: World) -> None:
    result, _ = ladder(world, "42", "41", None, trusted="42")
    assert result.answer == "42" and result.superseded_job_id is not None
    assert result.payments.keys() == {A, TRUSTED}


def test_ladder_needs_a_distinct_middle_provider(world: World) -> None:
    providers = {A: ScriptedProvider(default="1"), B: ScriptedProvider(default="1"), TRUSTED: ScriptedProvider(default="1")}
    for middle in (TRUSTED, MIDDLE):
        with pytest.raises(JobError):
            run_job(world.backend, CALLER, PROMPT, CLASS, BUDGET, providers, TRUSTED, random.Random(7), middle_address=middle)
