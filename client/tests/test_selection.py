from __future__ import annotations

import random
from collections import Counter
from fractions import Fraction
from pathlib import Path

import pytest
from conftest import BUDGET, CALLER, CLASS, PRICE_A, START_BALANCE, TRUSTED, A, B, C, D, World

from vw_client import selection_eval
from vw_client.job import run_job
from vw_client.model import JobState, ProviderRecord
from vw_client.provider import Provider, ProviderAnswer, ScriptedProvider
from vw_client.ranking import NotEnoughProviders
from vw_client.replay import POOLS, TRUSTED_MODEL, Calls, load_task_records, load_tasks
from vw_client.selection import (
    PairHistory,
    PairingPolicy,
    PairRecord,
    expected_agreement,
    expected_charge,
    score_pairs,
    select_pair_by_agreement,
    split_cost,
)

OTHER = bytes([0x0C]) * 32


def rec(address: bytes, jobs: int = 0, passes: int = 0, price: int = 10) -> ProviderRecord:
    return ProviderRecord(address, CLASS, jobs, passes, price)


def chosen(pair: tuple[ProviderRecord, ProviderRecord]) -> frozenset[bytes]:
    return frozenset(r.address for r in pair)


def test_pair_history_counts_unordered_pairs_per_class() -> None:
    history = PairHistory()
    history.observe(CLASS, A, B, True)
    history.observe(CLASS, B, A, False)
    history.observe(OTHER, A, B, True)
    assert history.get(CLASS, B, A) == PairRecord(CLASS, A, B, jobs=2, agreed=1)
    assert history.get(CLASS, A, C) == PairRecord(CLASS, A, C, jobs=0, agreed=0)
    assert history.records(OTHER) == [PairRecord(OTHER, A, B, 1, 1)]
    rebuilt = PairHistory(history.records())  # what a client reading public outcomes would build
    assert rebuilt.records() == history.records() and len(rebuilt.records()) == 2


def test_expected_agreement_and_charge_are_exact() -> None:
    a, b = rec(A, jobs=8, passes=7), rec(B, jobs=2, passes=1)  # SPEC pass rates 8/10 and 2/4
    prior = Fraction(8, 10) * Fraction(2, 4)
    assert expected_agreement(PairRecord(CLASS, A, B, 0, 0), a, b, prior_weight=8) == prior
    assert expected_agreement(PairRecord(CLASS, A, B, 8, 8), a, b, prior_weight=8) == (8 + 8 * prior) / 16
    assert expected_agreement(PairRecord(CLASS, A, B, 4, 0), a, b, prior_weight=8) == Fraction(8 * prior, 12)
    # Agreement pays both; otherwise the trusted provider and at most the dearer of the two.
    assert expected_charge(Fraction(1), 10, 12, 100) == 22
    assert expected_charge(Fraction(0), 10, 12, 100) == 112
    assert expected_charge(Fraction(1, 4), 10, 12, 100) == Fraction(22 + 3 * 112, 4)
    with pytest.raises(ValueError):
        PairingPolicy(explore_bps=10_001)
    with pytest.raises(ValueError):
        PairingPolicy(prior_weight=0)


def test_unproven_providers_are_tried_first() -> None:
    policy = PairingPolicy(explore_bps=0, min_jobs=3)
    records = [rec(A, 50, 50), rec(B, 50, 50), rec(C, 2, 0), rec(D, 0, 0)]
    for seed in range(20):
        pair = select_pair_by_agreement(
            records, PairHistory(), CLASS, 100, random.Random(seed), trusted_cost=100, policy=policy
        )
        assert chosen(pair) == {C, D}  # the two with the least evidence, whatever their record so far
    records = [rec(A, 50, 50), rec(B, 40, 40), rec(C, 3, 0), rec(D, 1, 0)]
    pair = select_pair_by_agreement(
        records, PairHistory(), CLASS, 100, random.Random(0), trusted_cost=100, policy=policy
    )
    assert chosen(pair) == {C, D}
    records = [rec(A, 50, 50), rec(B, 40, 40), rec(C, 3, 0), rec(D, 3, 0)]  # everyone has enough: exploit
    pair = select_pair_by_agreement(
        records, PairHistory(), CLASS, 100, random.Random(0), trusted_cost=100, policy=policy
    )
    assert chosen(pair) == {A, B}


def test_exploitation_follows_pair_history_over_individual_records() -> None:
    policy = PairingPolicy(explore_bps=0, min_jobs=0, prior_weight=8)
    records = [rec(A, 100, 90), rec(B, 100, 90), rec(C, 100, 80)]
    orders = (records, records[::-1])
    for seed in range(10):
        for order in orders:  # the result does not depend on the order of the records
            pair = select_pair_by_agreement(
                order, PairHistory(), CLASS, 100, random.Random(seed), trusted_cost=100, policy=policy
            )
            assert chosen(pair) == {A, B}  # best product of pass rates
    # A and B are individually better but their errors do not line up: together they rarely agree.
    history = PairHistory([PairRecord(CLASS, A, B, 40, 10), PairRecord(CLASS, A, C, 40, 36)])
    for seed in range(10):
        pair = select_pair_by_agreement(
            records, history, CLASS, 100, random.Random(seed), trusted_cost=100, policy=policy
        )
        assert chosen(pair) == {A, C}


def test_exploitation_prefers_the_cheaper_pair_at_equal_agreement() -> None:
    policy = PairingPolicy(explore_bps=0, min_jobs=0)
    records = [rec(A, 10, 10, price=10), rec(B, 10, 10, price=10), rec(C, 10, 10, price=30)]
    for seed in range(10):
        pair = select_pair_by_agreement(
            records, PairHistory(), CLASS, 1_000, random.Random(seed), trusted_cost=100, policy=policy
        )
        assert chosen(pair) == {A, B}
    with pytest.raises(NotEnoughProviders):
        select_pair_by_agreement(
            records, PairHistory(), CLASS, 1_000, random.Random(0), trusted_cost=100, max_total_cost=19
        )
    with pytest.raises(NotEnoughProviders):
        select_pair_by_agreement(records[:1], PairHistory(), CLASS, 1_000, random.Random(0), trusted_cost=100)
    capped = select_pair_by_agreement(
        records, PairHistory(), CLASS, 1_000, random.Random(0), trusted_cost=100, max_total_cost=20
    )
    assert chosen(capped) == {A, B}
    excluded = select_pair_by_agreement(
        records, PairHistory(), CLASS, 1_000, random.Random(0), trusted_cost=100, exclude=(A,)
    )
    assert chosen(excluded) == {B, C}


def test_exploration_rate_gives_every_pair_a_share() -> None:
    records = [rec(A, 100, 100), rec(B, 100, 100), rec(C, 100, 0), rec(D, 100, 0)]
    rng = random.Random(5)
    always = PairingPolicy(explore_bps=10_000, min_jobs=0)
    counts = Counter(
        chosen(select_pair_by_agreement(records, PairHistory(), CLASS, 100, rng, trusted_cost=100, policy=always))
        for _ in range(3_000)
    )
    assert len(counts) == 6 and all(400 < n < 600 for n in counts.values())  # uniform over the six pairs
    some = PairingPolicy(explore_bps=2_000, min_jobs=0)
    counts = Counter(
        chosen(select_pair_by_agreement(records, PairHistory(), CLASS, 100, rng, trusted_cost=100, policy=some))
        for _ in range(3_000)
    )
    best = counts[frozenset({A, B})]
    assert 2_400 < best < 2_600  # 80% exploited plus a sixth of the explored 20%
    assert all(counts[pair] > 50 for pair in counts)  # the weak providers still get work


def test_run_job_with_history_learns_which_pair_agrees(world: World) -> None:
    world.backend.set_price(C, CLASS, PRICE_A)
    world.backend.mint(CALLER, 100 * BUDGET)
    providers: dict[bytes, Provider] = {
        A: ScriptedProvider(default="wrong"),
        B: ScriptedProvider(default="42"),
        C: ScriptedProvider(default="42"),
        TRUSTED: ScriptedProvider(default="42"),
    }
    history, policy, rng = PairHistory(), PairingPolicy(explore_bps=0, min_jobs=3), random.Random(3)
    results = [
        run_job(world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, rng, history=history, policy=policy)
        for _ in range(40)
    ]
    # After the few jobs it takes to try everyone, only the pair that agrees is used.
    assert all({r.provider_a, r.provider_b} == {B, C} and r.state is JobState.PASSED for r in results[6:])
    assert sum(r.jobs for r in history.records(CLASS)) == 40
    together = history.get(CLASS, B, C)
    assert together.jobs == together.agreed >= 34
    assert history.get(CLASS, A, B).agreed == 0 and history.get(CLASS, A, C).agreed == 0
    assert world.stats(A)[1] == 0 and world.stats(A)[0] >= 3
    assert world.backend.escrow == 0
    # Without a history argument nothing changes: the v0.1 rule, and the history is left alone.
    run_job(world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, rng)
    assert sum(r.jobs for r in history.records(CLASS)) == 40


class Failing:
    def solve(self, task_prompt: str) -> str:
        raise TimeoutError("upstream timed out")


class Costed:
    def __init__(self, text: str, cost_nano: int) -> None:
        self.reply = ProviderAnswer(text, cost_nano)

    def solve(self, task_prompt: str) -> ProviderAnswer:
        return self.reply


def test_run_job_reports_every_call_with_its_cost_and_error(world: World) -> None:
    providers: dict[bytes, Provider] = {A: Failing(), B: Costed(" **42** ", 700), TRUSTED: Costed("42", 9_000)}
    result = run_job(world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, random.Random(1))
    assert result.state is JobState.RESOLVED and result.answer == "42"
    calls = {call.provider: call for call in result.calls}
    assert [call.role for call in result.calls] == ["cheap", "cheap", "trusted"]
    assert calls[A].answer is None and isinstance(calls[A].error, TimeoutError) and calls[A].cost_nano == 0
    assert (calls[B].answer, calls[B].cost_nano, calls[B].error) == (" **42** ", 700, None)
    assert (calls[TRUSTED].answer, calls[TRUSTED].cost_nano) == ("42", 9_000)
    assert sum(call.cost_nano for call in result.calls) == 9_700

    # An empty answer still reports what it cost; a plain string costs nothing; no trusted call on agreement.
    providers = {A: Costed("**", 300), B: ScriptedProvider(default="42"), TRUSTED: ScriptedProvider(default="42")}
    result = run_job(world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, random.Random(1))
    calls = {call.provider: call for call in result.calls}
    assert (calls[A].answer, calls[A].cost_nano, calls[A].error) == (None, 300, None) and calls[B].cost_nano == 0
    agreed = run_job(
        world.backend, CALLER, "q", CLASS, BUDGET, {A: Costed("1", 5), B: Costed("1", 6), TRUSTED: Failing()},
        TRUSTED, random.Random(1),
    )  # fmt: skip
    assert agreed.state is JobState.PASSED and sorted(c.cost_nano for c in agreed.calls) == [5, 6]
    assert world.backend.balance_of(CALLER) < START_BALANCE


def test_load_task_records_keeps_the_prompt(tmp_path: Path) -> None:
    package = tmp_path / "agent_economy" / "real"
    package.mkdir(parents=True)
    (tmp_path / "agent_economy" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "tasks.py").write_text(
        "from dataclasses import dataclass\n"
        "@dataclass\nclass T:\n    type: str\n    prompt: str\n    answer: str\n"
        "def make_tasks(n):\n    return [T('arith', f'What is {i} + 1?', str(i + 1)) for i in range(n)]\n",
        encoding="utf-8",
    )
    import sys

    cached = {name: sys.modules.pop(name) for name in list(sys.modules) if name.split(".")[0] == "agent_economy"}
    try:
        records = load_task_records(tmp_path, 3)
        assert records is not None and records[2].prompt == "What is 2 + 1?"
        assert (records[2].type, records[2].answer) == ("arith", "3")
        assert load_tasks(tmp_path, 3) == {0: ("arith", "1"), 1: ("arith", "2"), 2: ("arith", "3")}
        assert not list(tmp_path.rglob("__pycache__"))  # nothing written into the checkout
    finally:
        for name in [n for n in sys.modules if n.split(".")[0] == "agent_economy"]:
            del sys.modules[name]
        sys.modules.update(cached)
    assert load_task_records(tmp_path / "absent", 3) is None


# ---- the evaluation script -----------------------------------------------------------------


def synthetic_data() -> selection_eval.Data:
    """24 tasks of two types. Models 0 and 1 are always right, 2 is right on type x only, 3 and 4 never."""
    pool = selection_eval.POOL
    types = {t: ("x" if t % 2 == 0 else "y") for t in range(24)}
    truth = {t: str(100 + t) for t in types}
    answers: dict[str, dict[int, str]] = {model: {} for model in (*pool, TRUSTED_MODEL)}
    usd: dict[str, dict[int, float]] = {model: {} for model in (*pool, TRUSTED_MODEL)}
    for t, kind in types.items():
        for index, model in enumerate(pool):
            right = index < 2 or (index == 2 and kind == "x")
            answers[model][t] = truth[t] if right else f"wrong-{index}-{t}"
            usd[model][t] = 0.001
        answers[TRUSTED_MODEL][t], usd[TRUSTED_MODEL][t] = truth[t], 0.01
    return selection_eval.Data(Calls(answers, usd), types, truth)


def test_selection_eval_on_a_small_synthetic_slice() -> None:
    data = synthetic_data()
    results = selection_eval.evaluate(data, seeds=3)
    assert results["tasks"] == 24 and results["seeds"] == 3
    reference = results["references_all_tasks"]
    assert reference["hindsight_best_pair"]["cost_per_job_usd"]["mean"] == pytest.approx(0.002)  # always agrees
    assert reference["hindsight_best_pair"]["agreed_share"]["mean"] == 1.0
    assert reference["trusted_alone"]["cost_per_job_usd"]["mean"] == pytest.approx(0.01)
    assert reference["trusted_alone"]["correct_share"]["mean"] == 1.0
    assert reference["best_single_low_cost_alone"]["model"] == POOLS[5][0]
    online = results["online"]
    for name in ("agreement_rule", "v01_rule_pool5_per_type", "v01_rule_pool3_one_class"):
        assert online[name]["jobs_per_run"] == 24 and online[name]["correct_share"]["mean"] == 1.0
        assert len(online[name]["thirds"]) == 3 and online[name]["thirds"][0]["jobs_per_run"] == 8
        # A job costs two low-cost calls, plus the trusted call when it escalates.
        expected = 0.002 + 0.01 * (1 - online[name]["agreed_share"]["mean"])
        assert online[name]["cost_per_job_usd"]["mean"] == pytest.approx(expected)
    held_out = results["held_out"]
    assert held_out["agreement_rule_full_train"]["jobs_per_run"] == 12
    # With every pair seen on the training half, the frozen rule finds a pair that always agrees.
    assert held_out["agreement_rule_full_train"]["agreed_share"]["mean"] == 1.0
    assert held_out["agreement_rule_full_train"]["cost_per_job_usd"]["mean"] == pytest.approx(0.002)
    assert (
        held_out["agreement_rule_online_train"]["agreed_share"]["mean"]
        > held_out["v01_rule_online_train"]["agreed_share"]["mean"]
    )
    assert any(line.startswith("held out") for line in selection_eval.lines(results))


def test_selection_eval_measures_the_ladder_and_the_family_rule_when_the_middle_model_is_recorded() -> None:
    data = synthetic_data()
    assert "three_rungs" not in selection_eval.evaluate(data, seeds=1)["ladder"]["cold_start"]
    middle = selection_eval.MIDDLE_MODEL
    # The middle model is right on type x and has no opinion worth anything on type y.
    data.calls.answers[middle] = {t: (data.truth[t] if kind == "x" else f"middle-{t}") for t, kind in data.types.items()}
    data.calls.usd[middle] = dict.fromkeys(data.types, 0.003)
    ladder = selection_eval.evaluate(data, seeds=3)["ladder"]
    assert set(ladder["cold_start"]) == {"two_rungs", "two_rungs_cross_family", "three_rungs", "three_rungs_cross_family"}
    for name, summary in ladder["cold_start"].items():
        assert summary["correct_share"]["mean"] == 1.0, name
    three = ladder["cold_start"]["three_rungs"]
    # A disagreement costs the middle call, plus the trusted call when the middle answer matches neither.
    disagreed = 1 - three["agreed_share"]["mean"]
    assert 0.002 + 0.003 * disagreed <= three["cost_per_job_usd"]["mean"] <= 0.002 + 0.013 * disagreed + 1e-12
    assert any("three_rungs_cross_family" in line for line in selection_eval.lines(selection_eval.evaluate(data, seeds=1)))


def test_selection_eval_main_reports_missing_data(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert selection_eval.main(["--calls", str(tmp_path / "absent.jsonl")]) == 1
    assert "not found" in capsys.readouterr().out


def test_selection_eval_on_recorded_data() -> None:
    data = selection_eval.load()
    if data is None:
        pytest.skip("recorded calls or task definitions not present")
    results = selection_eval.evaluate(data, seeds=3)
    print("\n" + "\n".join(selection_eval.lines(results)))
    online, held_out, reference = results["online"], results["held_out"], results["references_all_tasks"]

    def cost(summary: dict) -> float:  # type: ignore[type-arg]
        return float(summary["cost_per_job_usd"]["mean"])

    # The ordering the README reports: hindsight < new rule < v0.1 rule < trusted alone.
    assert (
        cost(reference["hindsight_best_pair"])
        < cost(online["agreement_rule"])
        < cost(online["v01_rule_pool5_per_type"])
    )
    assert (
        cost(online["v01_rule_pool5_per_type"])
        < cost(online["v01_rule_pool3_one_class"])
        < cost(reference["trusted_alone"])
    )
    assert cost(held_out["agreement_rule_full_train"]) <= cost(held_out["agreement_rule_online_train"])
    assert cost(held_out["agreement_rule_online_train"]) < cost(held_out["v01_rule_online_train"])
    assert (
        online["agreement_rule"]["correct_share"]["mean"] >= reference["trusted_alone"]["correct_share"]["mean"] - 0.01
    )
    assert cost(online["agreement_rule"]["thirds"][2]) < cost(online["agreement_rule"]["thirds"][0])  # it learns


def test_run_job_can_select_from_given_reputation_without_recording(world: World) -> None:
    world.backend.set_price(C, CLASS, PRICE_A)
    world.backend.mint(CALLER, 100 * BUDGET)
    right = ScriptedProvider(default="42")
    providers: dict[bytes, Provider] = {A: right, B: right, C: right, TRUSTED: right}
    policy = PairingPolicy(explore_bps=0, min_jobs=3)
    # The caller's own statistics say A and C are proven and good and B is proven and bad.
    reputation = {A: (50, 50), B: (50, 0), C: (50, 50)}
    history = PairHistory([PairRecord(CLASS, A, C, 20, 20)])
    before = history.records()
    for seed in range(15):
        result = run_job(
            world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, random.Random(seed),
            history=history, policy=policy, reputation=reputation, record=False,
        )  # fmt: skip
        assert {result.provider_a, result.provider_b} == {A, C}
    assert history.records() == before  # read-only: fifteen jobs added nothing
    assert world.stats(B) == (0, 0)  # the backend's own record was not what selection used
    # A provider the mapping does not name counts as unproven, so the minimum-evidence step tries it.
    result = run_job(
        world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, random.Random(0),
        history=history, policy=policy, reputation={A: (50, 50), C: (50, 50)}, record=False,
    )  # fmt: skip
    assert B in {result.provider_a, result.provider_b}
    # The v0.1 rule honours the mapping too: B, with a failing record, ranks last of three but stays eligible.
    picked = Counter()
    for seed in range(60):
        r = run_job(
            world.backend, CALLER, "q", CLASS, BUDGET, providers, TRUSTED, random.Random(seed), reputation=reputation
        )
        picked[frozenset({r.provider_a, r.provider_b})] += 1
    assert len(picked) == 3


def test_score_pairs_prices_a_split_through_the_whole_ladder_and_chooses_nothing() -> None:
    a, b, c = rec(A, 10, 9, price=10), rec(B, 10, 9, price=20), rec(C, 10, 5, price=30)
    history = PairHistory()
    for agreed in (True, True, False, True):
        history.observe(CLASS, A, B, agreed)
    rows = score_pairs(
        [a, b, c], history, CLASS, 0, mid_cost=100, top_cost=1_000, mid_settles=Fraction(3, 4),
        families={A: "x", B: "y", C: "x"}, max_total_cost=45,
    )
    # A and C share a family; B and C cost 50 together, over the cap: only A with B is a candidate.
    assert [(r["a"], r["b"]) for r in rows] == [("0x" + A.hex(), "0x" + B.hex())]
    (row,) = rows
    agreement = expected_agreement(history.get(CLASS, A, B), a, b, 8)
    assert row["jobs"] == 4 and row["agreed"] == 3 and row["agreement"] == round(float(agreement), 4)
    assert row["current"] == round(float(expected_charge(agreement, 10, 20, 100)))
    split = 100 + Fraction(1, 4) * 1_000 + 20
    assert row["full"] == round(float(agreement * 30 + (1 - agreement) * split)) and row["full"] > row["current"]
    # Without a mid rung both prices send a split straight to the last rung.
    (bare,) = score_pairs([a, b], history, CLASS, 0, mid_cost=None, top_cost=1_000, mid_settles=Fraction(0))
    assert bare["full"] == bare["current"]


def test_untried_pairs_are_tried_cheapest_first_and_never_above_the_cap() -> None:
    records = [rec(A, price=900), rec(B, price=20), rec(C, price=10), rec(D, price=30)]
    history = PairHistory()
    for seed in range(20):

        def pick(recs: list[ProviderRecord], cap: int | None = None, seed: int = seed) -> frozenset[bytes]:
            return chosen(select_pair_by_agreement(recs, history, CLASS, 5_000, random.Random(seed), trusted_cost=100, max_total_cost=cap))

        assert pick(records) == {B, C}
        # Evidence still comes first: with those two tried once, the untried pair is next, dear or not.
        tried = [rec(A, price=900), rec(B, 1, 1, 20), rec(C, 1, 1, 10), rec(D, price=30)]
        assert pick(tried) == {A, D}
        assert pick(tried, 100) != {A, D}


def test_equal_untried_pairs_are_still_taken_at_random() -> None:
    records = [rec(a) for a in (A, B, C, D)]
    seen = {chosen(select_pair_by_agreement(records, PairHistory(), CLASS, 100, random.Random(s), trusted_cost=100)) for s in range(60)}
    assert len(seen) == 6


def test_a_dear_last_rung_makes_agreement_worth_paying_for() -> None:
    policy = PairingPolicy(explore_bps=0, min_jobs=0)
    records = [rec(A, 100, 95, 30), rec(B, 100, 95, 30), rec(C, 100, 80, 10), rec(D, 100, 80, 10)]
    history = PairHistory([PairRecord(CLASS, A, B, 100, 95), PairRecord(CLASS, C, D, 100, 80)])

    def pick(cost: int | Fraction) -> frozenset[bytes]:
        rng = random.Random(0)
        return chosen(select_pair_by_agreement(records, history, CLASS, 5_000, rng, trusted_cost=cost, policy=policy))

    assert split_cost(100, 2_000, Fraction(7, 10)) == 700 and split_cost(None, 2_000, Fraction(1)) == 2_000
    assert pick(100) == {C, D}  # the mid rung alone
    assert pick(split_cost(100, 2_000, Fraction(7, 10))) == {A, B}


def test_untried_pairs_of_nearly_the_same_price_share_the_work() -> None:
    records = [rec(A, price=10), rec(B, price=11), rec(C, price=12), rec(D, price=400)]
    seen = Counter(
        chosen(select_pair_by_agreement(records, PairHistory(), CLASS, 5_000, random.Random(s), trusted_cost=1_000)) for s in range(300)
    )
    assert set(seen) == {frozenset({A, B}), frozenset({A, C}), frozenset({B, C})}
    assert min(seen.values()) > 60


def test_agent_affinity_keeps_only_eligible_near_ties() -> None:
    records = [rec(A, price=10), rec(B, price=11), rec(C, price=12), rec(D, price=400)]
    for seed in range(20):

        def pick(prior: tuple[bytes, ...], excluded: tuple[bytes, ...] = (), seed: int = seed) -> frozenset[bytes]:
            pair = select_pair_by_agreement(
                records,
                PairHistory(),
                CLASS,
                5000,
                random.Random(seed),
                trusted_cost=1000,
                prior=prior,
                exclude=excluded,
            )
            return chosen(pair)

        assert pick((B, C)) == {B, C}
        assert pick((B, C), (B,)) == {A, C}
        assert D not in pick((A, D))


def test_agent_prices_both_preparations_even_when_only_one_wins() -> None:
    records = [rec(A, 100, 100, 100), rec(B, 100, 100, 100), rec(C, 100, 100, 170)]
    history = PairHistory([PairRecord(CLASS, A, B, 100, 50), PairRecord(CLASS, A, C, 100, 100)])
    policy = PairingPolicy(explore_bps=0, prior_weight=1)

    def pick(prior: tuple[bytes, ...] | None) -> frozenset[bytes]:
        return chosen(
            select_pair_by_agreement(
                records,
                history,
                CLASS,
                5000,
                random.Random(1),
                trusted_cost=200,
                policy=policy,
                require=(A,),
                prior=prior,
            )
        )

    assert pick(None) == {A, B}
    assert pick(()) == pick((A, B)) == {A, C}
