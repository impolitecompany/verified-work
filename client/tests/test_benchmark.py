"""The benchmark: canonicalisation, exclusions, every scorecard cell, the ladder and its fees, the spending
ceiling, the decision rules, and a snapshot of the offline demo. No test makes a network call."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from vw_client import benchmark as bm
from vw_client.benchmark import (
    ArmCase,
    Arms,
    BenchmarkError,
    CaseResult,
    ContractTerms,
    Example,
    Model,
    Runner,
    ScriptedAccess,
    Task,
    build_report,
    decide,
    prepare,
)
from vw_client.benchmark_demo import demo_set, write_demo
from vw_client.benchmark_report import render_html, render_markdown, render_scorecard_text, scorecard_rows

SNAPSHOT = Path(__file__).parent / "fixtures" / "benchmark_demo_snapshot.json"
TERMS = ContractTerms(fee_bps=200, flat_fee_units=500, gas_per_job=100_000, base_fee_wei=600_000_000)
CATALOG = (("MILK-EACH", "one carton"), ("MILK-CASE12", "case of 12"), ("RICE-EACH", "one bag"))


def task(rule: str = "catalog", **extra: Any) -> Task:
    catalog = CATALOG if rule == "catalog" else ()
    return Task(name="t", instruction="Pick the entry.", field="id", answer_format="one id", rule=rule, catalog=catalog, **extra)


# ---- canonicalisation ----------------------------------------------------------------------------


def test_exact_rule_only_trims() -> None:
    t = task("exact")
    assert t.canonical("  Abc  ") == "Abc" and t.canonical("abc") == "abc" and t.canonical("   ") is None
    assert not t.correct(t.canonical("abc"), "Abc") and t.correct(t.canonical(" Abc"), "Abc")


def test_casefold_rule_ignores_case_and_runs_of_whitespace() -> None:
    t = task("casefold")
    assert t.canonical("  New   YORK ") == t.canonical("new york") == "new york"
    assert t.canonical('"New York"') == "new york" and t.canonical("newyork") != "new york"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1,234.50", "1234.5"), ("$1,234.50", "1234.5"), ("1234.5 USD", "1234.5"), ("(120.00)", "-120"), ("-120", "-120"),
        ("0.00", "0"), ("-0", "0"), ("+7", "7"), (".5", "0.5"), ("twelve", None), ("12 or 13", None), ("(-5)", None), ("", None),
    ],
)  # fmt: skip
def test_numeric_rule_reads_amounts(text: str, expected: str | None) -> None:
    assert task("numeric").canonical(text) == expected


def test_numeric_tolerance_applies_to_scoring_and_not_to_agreement() -> None:
    t = task("numeric", tolerance=Decimal("0.01"))
    assert t.correct("100.01", "100") and t.correct("99.99", "100") and not t.correct("100.02", "100")
    assert t.canonical("100.01") != t.canonical("100")  # two models agree only on the same number
    assert not task("numeric").correct("100.01", "100")


def test_catalog_rule_accepts_only_catalog_ids() -> None:
    t = task()
    assert t.canonical(" milk-case12 ") == "MILK-CASE12" and t.canonical("MILK - EACH") == "MILK-EACH"
    assert t.canonical("MILK") is None and t.canonical("the case of 12") is None
    with pytest.raises(BenchmarkError):
        Task(name="t", instruction="i", field="f", answer_format="", rule="catalog")
    with pytest.raises(BenchmarkError):
        Task(name="t", instruction="i", field="f", answer_format="", rule="catalog", catalog=(("A B", ""), ("ab", "")))


def test_answer_pattern_and_unknown_rule() -> None:
    t = task("exact", answer_pattern=r"[A-Z]{3}-\d+")
    assert t.canonical("ABC-12") == "ABC-12" and t.canonical("abc-12") is None
    with pytest.raises(BenchmarkError):
        task("fuzzy")
    with pytest.raises(BenchmarkError):
        task("exact", answer_pattern="(")


def test_task_json_round_trip_and_catalog_file(tmp_path: Path) -> None:
    (tmp_path / "catalog.csv").write_text("# ids\nMILK-EACH,one carton\nMILK-CASE12\tcase of 12\n")
    data = {"instruction": "i", "field": "f", "rule": "catalog", "catalog_file": "catalog.csv"}
    t = Task.from_json(data, tmp_path)
    assert t.catalog == (("MILK-EACH", "one carton"), ("MILK-CASE12", "case of 12"))
    assert Task.from_json(t.to_json()).catalog == t.catalog and "MILK-CASE12: case of 12" in t.prompt("x")
    with pytest.raises(BenchmarkError):
        Task.from_json(data)  # a file name is not accepted without a directory to read it from
    with pytest.raises(BenchmarkError):
        Task.from_json({"field": "f", "rule": "exact"})


# ---- exclusions ----------------------------------------------------------------------------------


def test_exclusions_are_counted_by_reason_and_the_limit_is_enforced() -> None:
    rows: list[dict[str, Any]] = [
        {"id": "a", "input": "one carton", "label": "milk-each", "current": "MILK-EACH", "severity": "Critical"},
        {"id": "a", "input": "again", "label": "MILK-EACH"},
        {"id": "b", "input": "  ", "label": "MILK-EACH"},
        {"id": "c", "input": "x", "label": ""},
        {"id": "d", "input": "x", "label": "MILK-CASE6"},
        {"id": "e", "input": "x", "label": "MILK-EACH", "severity": "urgent"},
        {"id": "f", "input": "x", "label": "MILK-EACH", "exclude": "customer asked"},
        {"input": "no id", "label": "RICE-EACH"},
        {"id": "g", "input": "y", "label": "RICE-EACH"},
        {"id": "h", "input": "z", "label": "RICE-EACH"},
    ]
    examples, excluded = prepare(rows, task(), limit=3)
    assert [e.id for e in examples] == ["a", "row-8", "g"]
    assert examples[0] == Example("a", "one carton", "MILK-EACH", "MILK-EACH", "critical") and examples[1].current is None
    assert {x.id: x.reason for x in excluded} == {
        "a": "duplicate_id", "b": "empty_input", "c": "missing_label", "d": "label_not_in_allowed_form",
        "e": "unknown_severity", "f": "marked: customer asked", "h": "over_limit",
    }  # fmt: skip
    report = build_report(task(), [], excluded=excluded, submitted=len(rows), eligible=3)
    assert report["counts"] == {
        "submitted": 10, "eligible": 3, "excluded": 7, "completed": 0, "not_run": 3,
        "exclusions": {
            "duplicate_id": 1, "empty_input": 1, "label_not_in_allowed_form": 1, "marked: customer asked": 1,
            "missing_label": 1, "over_limit": 1, "unknown_severity": 1,
        },
    }  # fmt: skip


def test_rows_are_read_from_jsonl_and_csv(tmp_path: Path) -> None:
    (tmp_path / "e.csv").write_text("id,input,label,current\n1,one carton,MILK-EACH,\n2,a case,MILK-CASE12,MILK-EACH\n")
    (tmp_path / "e.jsonl").write_text('{"id": 1, "input": "one carton", "label": "MILK-EACH"}\n\n')
    examples, _ = prepare(bm.read_rows(tmp_path / "e.csv"), task())
    assert [(e.id, e.current) for e in examples] == [("1", None), ("2", "MILK-EACH")]
    assert prepare(bm.read_rows(tmp_path / "e.jsonl"), task())[0][0].id == "1"
    (tmp_path / "bad.jsonl").write_text("not json\n")
    with pytest.raises(BenchmarkError):
        bm.read_rows(tmp_path / "bad.jsonl")


# ---- the scorecard, cell by cell -----------------------------------------------------------------


def case(ident: str, label: str, severity: str, current: str | None, **arms: ArmCase) -> CaseResult:
    t = task()
    example = Example(ident, f"input {ident}", label, current, severity)
    before = t.canonical(current)
    return CaseResult(example, {"current": ArmCase(before, t.correct(before, label), 4_000_000), **arms})


def arm(answer: str | None, label: str, cost: int, **extra: Any) -> ArmCase:
    return ArmCase(answer, answer == label, cost, **extra)


E, C, R = "MILK-EACH", "MILK-CASE12", "RICE-EACH"


def hand_built() -> list[CaseResult]:
    """Six examples. Current: right on 1, 2, 3, 6; wrong on 4; missing on 5."""
    return [
        # 1: everyone right.
        case("1", E, "normal", E, cheap_alone=arm(E, E, 100), checked=arm(E, E, 300, rung="low_cost", pair_agreed=True, calls=2, fee_units=500, flat_fee_units=500)),
        # 2: critical; cheap wrong (new critical mistake); the pair agreed on the wrong answer.
        case("2", C, "critical", C, cheap_alone=arm(E, C, 100), checked=arm(E, C, 300, rung="low_cost", pair_agreed=True, calls=2, fee_units=500, flat_fee_units=500)),
        # 3: cheap gives no answer; the mid model decided, rightly.
        case("3", C, "high", C, cheap_alone=arm(None, C, 150, calls=2, retries=1), checked=arm(C, C, 900, rung="mid", calls=4, retries=1, fee_units=520, flat_fee_units=500)),
        # 4: current wrong; both arms fix it; the trusted model decided.
        case("4", R, "normal", E, cheap_alone=arm(R, R, 100), checked=arm(R, R, 2_000, rung="trusted", calls=4, fee_units=560, flat_fee_units=500)),
        # 5: current missing; cheap right, checked unresolved.
        case("5", E, "low", None, cheap_alone=arm(E, E, 100), checked=arm(None, E, 2_500, rung="nobody", calls=4)),
        # 6: critical; cheap right, checked wrong after the mid model decided.
        case("6", C, "critical", C, cheap_alone=arm(C, C, 100), checked=arm(E, C, 1_000, rung="mid", calls=3, fee_units=510, flat_fee_units=500)),
    ]


def test_every_scorecard_cell_on_hand_built_cases() -> None:
    report = build_report(task(), hand_built(), terms=TERMS, current_cost_known=True)
    current, cheap, checked = report["scorecard"]
    assert [a["arm"] for a in report["scorecard"]] == ["current", "cheap_alone", "checked"]

    assert (current["eligible"], current["answered"], current["missing"], current["correct"], current["wrong"]) == (6, 5, 1, 4, 1)
    assert current["critical_wrong"] == 0 and current["accuracy"] == 0.6667 and "versus_current" not in current
    assert current["model_spend_usd"] == "0.024000" and current["total_cost_usd"] == "0.024000"
    assert current["cost_per_correct_usd"] == "0.006000" and current["fees_usd"] is None

    assert (cheap["missing"], cheap["correct"], cheap["wrong"], cheap["critical_wrong"]) == (1, 4, 1, 1)
    assert (cheap["calls"], cheap["retries"]) == (2, 1)  # only the calls the hand-built cases name
    assert cheap["versus_current"] == {
        "changed_answers": 4, "mistakes_fixed": 2, "new_mistakes": 2, "critical_new_mistakes": 1,
        "accuracy_difference": 0.0, "difference_interval_95": cheap["versus_current"]["difference_interval_95"],
        "distinguishable": False, "savings_usd": "0.023999", "break_even_cost_of_a_new_error_usd": "0.012000",
    }  # fmt: skip
    assert cheap["model_spend_usd"] == "0.000001" and cheap["cost_per_correct_usd"] == "0.000000"

    assert (checked["answered"], checked["missing"], checked["correct"], checked["wrong"], checked["critical_wrong"]) == (5, 1, 3, 2, 2)
    assert checked["decided_by"] == {"low_cost": 2, "mid": 2, "trusted": 1, "nobody": 1}
    assert checked["wrong_agreements"] == 1 and (checked["calls"], checked["retries"]) == (19, 1)
    versus = checked["versus_current"]
    assert (versus["mistakes_fixed"], versus["new_mistakes"], versus["critical_new_mistakes"]) == (1, 2, 2)
    assert versus["changed_answers"] == 3 and versus["accuracy_difference"] == -0.1667
    # Spend is 7,000 nano-dollars; fees are 2,590 units of a 6-decimal token, 0.00259 USD.
    assert checked["model_spend_usd"] == "0.000007" and checked["fees_usd"] == "0.002590"
    assert checked["total_cost_usd"] == "0.002597" and checked["cost_per_correct_usd"] == "0.000866"
    assert versus["savings_usd"] == "0.021403" and versus["break_even_cost_of_a_new_error_usd"] == "0.010702"
    # Gas: 100,000 gas x 0.6 gwei = 0.00006 USD per settled job, five settled.
    assert checked["settlement_gas_usd"] == "0.000300"
    # Settlement, part by part: five settled jobs at a flat fee of 500 units, and 90 units of percentage fee.
    assert checked["settlement_cost"] == {
        "jobs_settled": 5, "percentage_fee_usd": "0.000090", "flat_fee_usd": "0.002500", "fees_total_usd": "0.002590",
        "flat_fee_share_of_total_cost": 0.9626, "estimated_gas_usd": "0.000300",
    }  # fmt: skip
    assert "settlement_cost" not in cheap
    header, rows = scorecard_rows(report)
    lines = {row[0]: row[header.index("Checked pipeline")] for row in rows}
    assert lines["Settlement: percentage fee (estimate)"] == "$0.000090" and lines["Settlement: flat fee (estimate)"] == "$0.002500"
    assert lines["Settlement: fees, total"] == "$0.002590" and lines["Settlement: gas (estimate, not in total)"] == "$0.000300"
    assert lines["Flat fee as a share of total cost"] == "96.3%"
    assert report["decision"]["decision"] == "collect more evidence" and report["decision"]["rule"] == 1  # six examples


def test_new_and_fixed_mistakes_are_never_netted() -> None:
    cases = [
        case("1", E, "normal", E, checked=arm(C, E, 1, rung="low_cost")),  # new mistake
        case("2", E, "normal", C, checked=arm(E, E, 1, rung="low_cost")),  # fixed
    ]
    versus = build_report(task(), cases, terms=TERMS)["scorecard"][1]["versus_current"]
    assert (versus["mistakes_fixed"], versus["new_mistakes"], versus["accuracy_difference"]) == (1, 1, 0.0)


def test_changed_answers_put_the_most_consequential_new_mistake_first() -> None:
    changed = build_report(task(), hand_built(), terms=TERMS)["changed_answers"]
    assert [entry["id"] for entry in changed] == ["2", "6", "3", "4", "5"]
    first = changed[0]
    assert first["new_mistake_in"] == ["checked", "cheap_alone"] and first["severity"] == "critical"
    assert first["answers"] == {"current": C, "cheap_alone": E, "checked": E} and first["decided_by"] == "low_cost"
    assert first["input"] == "input 2" and first["label"] == C
    assert changed[1]["new_mistake_in"] == ["checked"] and changed[2]["new_mistake_in"] == ["cheap_alone"]
    assert changed[3]["fixed_in"] == ["checked", "cheap_alone"] and changed[3]["decided_by"] == "trusted"
    assert changed[4]["fixed_in"] == ["cheap_alone"] and changed[4]["answers"]["checked"] is None
    # Critical outranks the arm: a critical new mistake of the cheap arm alone comes before a normal one of the checked arm.
    cases = [
        case("n", E, "normal", E, cheap_alone=arm(E, E, 1), checked=arm(C, E, 1)),
        case("c", E, "critical", E, cheap_alone=arm(C, E, 1), checked=arm(E, E, 1)),
    ]
    assert [entry["id"] for entry in build_report(task(), cases, terms=TERMS)["changed_answers"]] == ["c", "n"]


def test_without_a_current_column_there_is_no_comparison() -> None:
    cases = [case(str(i), E, "normal", None, checked=arm(E if i else C, E, 1, rung="low_cost")) for i in range(40)]
    report = build_report(task(), cases, terms=TERMS)
    assert [a["arm"] for a in report["scorecard"]] == ["checked"] and "versus_current" not in report["scorecard"][0]
    assert report["decision"]["rule"] == 1 and "no answers of the current system" in report["decision"]["reason"]
    assert [entry["id"] for entry in report["changed_answers"]] == ["0"]  # differs from the label


def test_intervals() -> None:
    low, high = bm.wilson(8, 10)
    assert (round(low, 4), round(high, 4)) == (0.4902, 0.9433)
    assert bm.wilson(0, 0) == (0.0, 1.0) and bm.wilson(10, 10)[1] > 0.9999 and bm.wilson(0, 10)[0] == 0.0
    low, high = bm.difference_interval(90, 100, 70, 100)
    assert low > 0 and round(low, 3) == 0.09 and round(high, 3) == 0.306
    low, high = bm.difference_interval(52, 100, 50, 100)
    assert low < 0 < high


# ---- the decision rules --------------------------------------------------------------------------


def score(fixed: int, new: int, critical: int, interval: tuple[float, float], total: int | None, current_total: int | None) -> dict[str, Any]:
    versus = {
        "mistakes_fixed": fixed, "new_mistakes": new, "critical_new_mistakes": critical, "accuracy_difference": sum(interval) / 2,
        "difference_interval_95": list(interval),
    }  # fmt: skip
    return {
        "checked": {"versus_current": versus, "_total_nano": total, "total_cost_usd": bm.usd(total), "missing": 0},
        "current": {"_total_nano": current_total, "total_cost_usd": bm.usd(current_total), "missing": 0},
    }


def verdict(arms: dict[str, Any], **changes: Any) -> tuple[str, int]:
    settings: dict[str, Any] = {"partial": False, "completed": 100, "has_current": True, "min_eligible": 30} | changes
    result = decide(arms, **settings)
    return result["decision"], result["rule"]


def test_decision_rules() -> None:
    better = score(8, 1, 0, (0.02, 0.12), 50, 100)
    # Rule 1: thin evidence, whatever the numbers say.
    assert verdict(better, partial=True) == ("collect more evidence", 1)
    assert verdict(better, completed=29) == ("collect more evidence", 1)
    assert verdict(better, has_current=False) == ("collect more evidence", 1)
    assert verdict({"current": better["current"]}) == ("collect more evidence", 1)
    gaps = score(8, 1, 0, (0.02, 0.12), 50, 100)
    gaps["current"]["missing"] = 11
    assert verdict(gaps) == ("collect more evidence", 1)
    gaps["current"]["missing"] = 10
    assert verdict(gaps) == ("test a limited switch", 4)
    # Rule 2: a critical new mistake, even when the arm is measurably better and cheaper.
    assert verdict(score(8, 1, 1, (0.02, 0.12), 50, 100)) == ("collect more evidence", 2)
    # Rules 3 and 4: the interval excludes zero.
    assert verdict(score(1, 9, 0, (-0.15, -0.01), 50, 100)) == ("keep current", 3)
    assert verdict(better) == ("test a limited switch", 4)
    # Rule 5: the interval includes zero.
    assert verdict(score(3, 3, 0, (-0.05, 0.05), 50, 100)) == ("test a limited switch", 5)
    assert verdict(score(3, 4, 0, (-0.05, 0.05), 50, 100)) == ("collect more evidence", 5)
    assert verdict(score(4, 3, 0, (-0.05, 0.05), 100, 100)) == ("collect more evidence", 5)
    assert verdict(score(4, 3, 0, (-0.05, 0.05), 50, None)) == ("collect more evidence", 5)
    assert verdict(score(3, 3, 0, (-0.05, 0.05), 120, 100)) == ("keep current", 5)
    assert verdict(score(3, 3, 0, (-0.05, 0.05), 50, None)) == ("keep current", 5)
    assert verdict(score(0, 0, 0, (0.0, 0.0), 120, 100)) == ("keep current", 5)


# ---- running: the ladder, its fees, retries, the ceiling -----------------------------------------


PRICE = {"a": (100_000_000, 400_000_000), "b": (150_000_000, 600_000_000), "m": (800_000_000, 4_000_000_000), "t": (3_000_000_000, 15_000_000_000)}
FAMILY = {"a": "one", "b": "two", "m": "three", "t": "four"}
INPUTS = {
    "agree": (E, {"a": E, "b": E}),
    "wrong_agreement": (C, {"a": E, "b": E}),
    "mid_decides": (C, {"a": E, "b": C, "m": C}),
    "mid_matches_neither": (C, {"a": E, "b": R, "m": C, "t": C}),
    "b_silent": (E, {"a": E, "b": "", "m": E}),
    "bad_form": (E, {"a": "the single carton", "b": E, "m": E}),
    "nobody": (E, {"a": E, "b": C, "m": R, "t": ""}),
}


def runner(t: Task, ceiling: int = 10**9, terms: ContractTerms = TERMS, arms: Arms | None = None, **settings: Any) -> Runner:
    models = {}
    for name in "abmt":
        outputs = {t.prompt(text): answers.get(name, "") for text, (_, answers) in INPUTS.items()}
        access = ScriptedAccess(outputs, in_nano_per_mtok=PRICE[name][0], out_nano_per_mtok=PRICE[name][1])
        models[name] = Model(name, access, FAMILY[name], *PRICE[name], max_tokens=64, overhead_tokens=0, live=False)
    arms = arms or Arms(cheap_alone="a", low_cost=("a", "b"), mid="m", trusted="t", expensive_alone="t")
    return Runner(task=t, models=models, arms=arms, ceiling_nano=ceiling, terms=terms, current_cost_nano=None, **settings)


def examples() -> list[Example]:
    return [Example(name, name, label, None) for name, (label, _) in INPUTS.items()]


def test_the_ladder_escalates_as_the_contract_settles() -> None:
    t = task()
    run = runner(t)
    results = {example.id: run._case(example).arms for example in examples()}
    checked = {name: arms["checked"] for name, arms in results.items()}
    assert {name: (c.rung, c.answer, c.correct, c.pair_agreed) for name, c in checked.items()} == {
        "agree": ("low_cost", E, True, True),
        "wrong_agreement": ("low_cost", E, False, True),
        "mid_decides": ("mid", C, True, False),
        "mid_matches_neither": ("trusted", C, True, False),
        "b_silent": ("mid", E, True, False),
        "bad_form": ("mid", E, True, False),
        "nobody": ("nobody", None, False, False),
    }
    # Calls: the pair, then the mid model only on disagreement, then the trusted model only when the mid
    # model matched neither. A failed call is retried once; an answer in a wrong form is not.
    assert {name: (c.calls, c.retries) for name, c in checked.items()} == {
        "agree": (2, 0), "wrong_agreement": (2, 0), "mid_decides": (3, 0), "mid_matches_neither": (4, 0),
        "b_silent": (4, 1), "bad_form": (3, 0), "nobody": (5, 1),
    }  # fmt: skip
    # A model shared by two arms is called once per example and its cost counted in both.
    assert run.models["a"].access.calls == 7 and run.models["t"].access.calls == 13  # type: ignore[attr-defined]
    assert results["agree"]["cheap_alone"].cost_nano == checked["agree"].cost_nano - 0 - _cost(t, "b", "agree")
    assert results["bad_form"]["cheap_alone"].answer is None and not results["bad_form"]["cheap_alone"].correct
    assert sum(c.cost_nano or 0 for arms in results.values() for c in (arms["checked"],)) <= run.spent_nano


def _cost(t: Task, name: str, text: str) -> int:
    tokens = len(t.prompt(text).encode()) // 4
    return -(-(tokens * PRICE[name][0] + 40 * PRICE[name][1]) // 1_000_000)


def test_fees_follow_the_configured_contract_terms() -> None:
    t = task()
    agree = Example("agree", "agree", E, None)
    cost_a, cost_b = _cost(t, "a", "agree"), _cost(t, "b", "agree")
    price_a, price_b = -(-cost_a // 1000), -(-cost_b // 1000)

    def fee(terms: ContractTerms) -> tuple[int, int]:
        result = runner(t, terms=terms)._case(agree).arms["checked"]
        return result.fee_units, result.charged_units

    half = lambda price, bps: price * bps // 20_000
    assert fee(TERMS) == (500 + 2 * half(price_a, 200) + 2 * half(price_b, 200), price_a + price_b + 500 + half(price_a, 200) + half(price_b, 200))
    assert fee(ContractTerms(fee_bps=0, flat_fee_units=0)) == (0, price_a + price_b)
    assert fee(ContractTerms(fee_bps=0, flat_fee_units=1200))[0] == 1200
    assert runner(t, terms=ContractTerms(fee_bps=300, flat_fee_units=1200))._case(agree).arms["checked"].flat_fee_units == 1200
    assert fee(ContractTerms(fee_bps=1000, flat_fee_units=0))[0] == 2 * half(price_a, 1000) + 2 * half(price_b, 1000)
    # Nobody decided: the contract takes nothing.
    assert runner(t)._case(Example("nobody", "nobody", E, None)).arms["checked"].fee_units == 0
    with pytest.raises(BenchmarkError):
        runner(t, terms=None)  # type: ignore[arg-type]
    with pytest.raises(BenchmarkError):
        ContractTerms.from_json({"fee_bps": 200})


def test_the_checked_arm_needs_two_vendor_families() -> None:
    t = task()
    FAMILY["b"] = "one"
    try:
        with pytest.raises(BenchmarkError, match="different vendor families"):
            runner(t)
    finally:
        FAMILY["b"] = "two"
    with pytest.raises(BenchmarkError):
        runner(t, arms=Arms(low_cost=("a", "a"), trusted="t"))
    with pytest.raises(BenchmarkError):
        runner(t, arms=Arms(low_cost=("a", "b")))
    with pytest.raises(BenchmarkError):
        runner(t, arms=Arms(cheap_alone="zzz"))


def test_the_spending_ceiling_stops_the_run_before_a_call_that_could_exceed_it() -> None:
    t = task()
    full = runner(t)
    complete = full.run(examples())
    assert not complete["partial"] and complete["counts"]["completed"] == 7
    assert complete["spending"]["spent_usd"] == bm.usd(full.spent_nano)

    ceiling = full.spent_nano // 2
    capped = runner(t, ceiling=ceiling)
    report = capped.run(examples())
    done = report["counts"]["completed"]
    assert report["partial"] and report["stopped"] == "spending_ceiling" and 0 < done < 7
    assert report["counts"]["not_run"] == 7 - done and capped.spent_nano <= ceiling
    assert all(arm["eligible"] == done for arm in report["scorecard"])  # every arm on the same completed examples
    assert report["spending"]["spent_on_the_dropped_example_usd"] == bm.usd(capped.dropped_nano)
    assert report["decision"]["decision"] == "collect more evidence" and report["decision"]["rule"] == 1
    assert "PARTIAL REPORT" in render_markdown(report) and "PARTIAL REPORT" in render_html(report)
    assert "PARTIAL REPORT" in render_scorecard_text(report)

    # The check uses the worst case at posted prices: with room for less than one call nothing is called.
    first = t.prompt("agree")
    nothing = runner(t, ceiling=full.models["a"].worst_case_nano(first) - 1)
    assert nothing.run(examples())["counts"]["completed"] == 0 and nothing.spent_nano == 0
    assert nothing.models["a"].access.calls == 0  # type: ignore[attr-defined]
    with pytest.raises(BenchmarkError):
        runner(t, ceiling=0)


def test_worst_case_bounds_the_measured_cost_of_a_call() -> None:
    model = Model("m", ScriptedAccess({}, in_nano_per_mtok=1, out_nano_per_mtok=1), "f", 3_000_000_000, 15_000_000_000, max_tokens=100)
    prompt = "x" * 1000
    assert model.worst_case_nano(prompt) == (1000 + 256) * 3000 + 100 * 15_000
    assert Model("p", ScriptedAccess({}, in_nano_per_mtok=0, out_nano_per_mtok=0), "f", per_call_nano=5_000_000).worst_case_nano(prompt) == 5_000_000


# ---- configuration and an OpenAI-compatible endpoint, without a network -------------------------


class FakeHttp:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: float) -> Any:
        self.requests.append({"url": url, "json": json, "headers": headers})
        body = {"choices": [{"message": {"content": "It is a case.\nANSWER: MILK-CASE12"}}], "usage": {"prompt_tokens": 200, "completion_tokens": 10}}

        class Response:
            def json(self) -> Any:
                return body

        return Response()


def test_an_openai_compatible_model_is_configured_from_posted_prices_and_an_environment_variable() -> None:
    t = task()
    spec = {
        "live": {
            "kind": "openai", "base_url": "https://models.example/v1", "model": "small-1", "api_key_env": "BENCH_KEY",
            "family": "vendor", "input_usd_per_mtok": "0.15", "output_usd_per_mtok": "0.60", "max_tokens": 128,
        }
    }  # fmt: skip
    with pytest.raises(BenchmarkError, match="api_key_env"):
        bm.build_models(spec, t, [], env={})
    with pytest.raises(BenchmarkError, match="posted prices"):
        bm.build_models({"live": spec["live"] | {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0"}}, t, [], env={"BENCH_KEY": "k"})
    with pytest.raises(BenchmarkError):
        bm.build_models({"x": {"kind": "recorded", "path": "x.jsonl"}}, t, [])  # no directory: files are not read
    http = FakeHttp()
    models = bm.build_models(spec, t, [], env={"BENCH_KEY": "secret-key"}, http=http)
    run = Runner(task=t, models=models, arms=Arms(cheap_alone="live"), ceiling_nano=10**9)
    report = run.run([Example("1", "a case of 12", C, E)])
    assert http.requests[0]["url"] == "https://models.example/v1/chat/completions"
    assert http.requests[0]["headers"] == {"Authorization": "Bearer secret-key"} and http.requests[0]["json"]["max_tokens"] == 128
    cheap = report["scorecard"][1]
    assert cheap["correct"] == 1 and cheap["model_spend_usd"] == "0.000036"  # 200 x 0.15 + 10 x 0.60 per million
    assert report["models"]["live"]["live"] is True and "measured" in report["basis"]["model_spend"]
    assert "secret-key" not in json.dumps(report)


def test_configuration_errors_are_reported() -> None:
    good = {"ceiling_usd": "1", "models": {}, "arms": {"cheap_alone": "a"}}
    config = bm.RunConfig.from_json(good)
    assert config.ceiling_nano == 10**9 and config.terms is None and config.current_cost_nano is None
    for bad in ({"models": {}, "arms": {}}, good | {"ceiling_usd": "lots"}, good | {"arms": {"checked": {"low_cost": ["a"]}}}):
        with pytest.raises(BenchmarkError):
            bm.RunConfig.from_json(bad)
    assert bm.usd_to_nano("0.0000000001") == 1 and bm.usd(1_499) == "0.000001" and bm.usd(None) is None


# ---- the offline demo ----------------------------------------------------------------------------


def demo_report(case: str, tmp_path: Path) -> dict[str, Any]:
    directory = write_demo(case, tmp_path / case)
    return bm.run_files(directory / "examples.jsonl", directory / "task.json", directory / "config.json", directory, quiet=True)


@pytest.mark.parametrize("case", ["orders", "invoices"])
def test_demo_run_matches_the_snapshot(case: str, tmp_path: Path) -> None:
    """The generator, the scripted models and the scoring are deterministic: the same seed gives these numbers."""
    report = demo_report(case, tmp_path)
    got = {"scorecard": report["scorecard"], "decision": {k: report["decision"][k] for k in ("decision", "rule")}, "counts": report["counts"]}
    assert got == json.loads(SNAPSHOT.read_text())[case]


@pytest.mark.parametrize("case", ["orders", "invoices"])
def test_demo_labels_are_right_by_construction_and_the_report_shows_a_wrong_agreement(case: str, tmp_path: Path) -> None:
    data = demo_set(case)
    assert len(data.rows) == 100 and len({row["id"] for row in data.rows}) == 100 and len({row["input"] for row in data.rows}) == 100
    assert demo_set(case).rows == data.rows and demo_set(case, seed=2).rows != data.rows
    kinds = {row["kind"] for row in data.rows}
    assert kinds == ({"plain_each", "plain_case", "pack_size_trap", "unit_trap"} if case == "orders" else {"plain", "partial_payment", "credit_note"})
    if case == "orders":
        for row in data.rows:
            wants_case = row["kind"] in ("plain_case", "pack_size_trap")
            assert ("-CASE" in row["label"]) == wants_case and row["label"] in {item for item, _ in data.catalog}
    else:
        for row in data.rows:
            assert (Decimal(row["label"]) < 0) == (row["kind"] == "credit_note")
            if row["kind"] == "partial_payment":
                assert "Balance due: " in row["input"] and bm.parse_number(row["input"].split("Balance due: ")[1]) == Decimal(row["label"])
    report = demo_report(case, tmp_path)
    checked = next(arm for arm in report["scorecard"] if arm["arm"] == "checked")
    assert report["counts"]["completed"] == 100 and not report["partial"] and checked["wrong_agreements"] > 0
    assert checked["decided_by"]["mid"] > 0 and checked["decided_by"]["trusted"] > 0 and checked["retries"] > 0
    cheap = next(arm for arm in report["scorecard"] if arm["arm"] == "cheap_alone")
    assert cheap["correct"] < checked["correct"]
    assert any(entry["new_mistake_in"] for entry in report["changed_answers"])
    assert "scripted or recorded" in report["basis"]["model_spend"]


def test_reports_are_self_contained_and_plain(tmp_path: Path) -> None:
    report = demo_report("orders", tmp_path)
    page, text = render_html(report), render_markdown(report)
    for needle in ("http://", "https://", "<script", "<link", "<img", "@import", "url("):
        assert needle not in page
    assert page.startswith("<!DOCTYPE html>") and "<strong>Decision:</strong>" in page and "<strong>Limits:</strong>" in page
    assert "**Decision:**" in text and "**Reason:**" in text and "**Limits:**" in text and "## Changed answers" in text
    assert all(ord(char) < 0x2000 for char in page + text)  # no emojis or pictographs
    assert (tmp_path / "orders" / "report.json").exists() and (tmp_path / "orders" / "report.html").read_text() == page
    assert json.loads((tmp_path / "orders" / "report.json").read_text()) == report
    assert "&lt;" in render_html(report | {"task": report["task"] | {"name": "<b>x</b>"}})


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert bm.main(["demo", "--case", "invoices", "--out", str(tmp_path / "d"), "--examples", "40"]) == 0
    out = capsys.readouterr().out
    assert "Decision:" in out and "Checked pipeline" in out and (tmp_path / "d" / "report.md").exists()
    config = json.loads((tmp_path / "d" / "config.json").read_text())
    (tmp_path / "d" / "config.json").write_text(json.dumps(config | {"ceiling_usd": "0.002"}))
    args = ["run", "--examples", str(tmp_path / "d" / "examples.jsonl"), "--task", str(tmp_path / "d" / "task.json")]
    assert bm.main([*args, "--config", str(tmp_path / "d" / "config.json"), "--out", str(tmp_path / "o")]) == 3  # partial
    assert json.loads((tmp_path / "o" / "report.json").read_text())["partial"] is True
    (tmp_path / "d" / "config.json").write_text("{}")
    assert bm.main([*args, "--config", str(tmp_path / "d" / "config.json"), "--out", str(tmp_path / "o")]) == 2
    assert "error:" in capsys.readouterr().err


def test_the_report_says_when_a_model_gave_no_answer() -> None:
    """A model that fell silent weakens every arm that uses it: the report must not look like a full run."""
    report = runner(task()).run(examples())
    assert report["models"]["b"]["failed_calls"] == 2 and report["models"]["a"]["failed_calls"] == 0
    limits = report["decision"]["limits"]
    assert any(line.startswith("2 call(s) to b gave no answer") for line in limits)
    assert not any("call(s) to a " in line for line in limits)
