"""The evidence on an answer: recorded beside settlement, never part of it (evidence.py)."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import Market, running_market
from test_market_api import AGREE, NOBODY, api, new_key, specs

from vw_service.app import create_app
from vw_service.evidence import Checks, findings
from vw_service.market_api import MarketRuntime


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        market.extra["client"] = TestClient(
            create_app(market.settings, market=MarketRuntime(market.relayer, market.caller), store=market.store)
        )
        yield market


def results(evidence: list[dict[str, Any]]) -> dict[str, str]:
    return {finding["property"]: finding["result"] for finding in evidence}


@pytest.mark.parametrize(
    ("answer", "checks", "expected"),
    [
        ("yes", Checks(one_of=("yes", "no")), {"allowed_answer": "passed"}),
        ("**yes**", Checks(one_of=("yes",)), {"allowed_answer": "passed"}),  # settlement's equality
        ("Yes", Checks(one_of=("yes",)), {"allowed_answer": "failed"}),
        ("11", Checks(minimum=Decimal(1), maximum=Decimal(11), whole=True), {"number_in_range": "passed"}),
        ("1.5", Checks(whole=True), {"number_in_range": "failed"}),
        ("0", Checks(minimum=Decimal(1)), {"number_in_range": "failed"}),
        ("1e9999999", Checks(whole=True), {"number_in_range": "failed"}),
        ("NaN", Checks(maximum=Decimal(3)), {"number_in_range": "failed"}),
        ("9" * 31, Checks(whole=True), {"number_in_range": "failed"}),
        (None, Checks(one_of=("yes",), whole=True), {"allowed_answer": "unknown", "number_in_range": "unknown"}),
        ("yes", None, {}),
    ],
)
def test_each_rule_covers_its_own_property_only(answer: str | None, checks: Checks | None, expected: dict[str, str]) -> None:
    assert results(findings(answer, checks)) == expected | {"correctness": "unknown"}


def test_a_failed_rule_is_recorded_and_changes_nothing_else(world: Market) -> None:
    key_id, headers = new_key(world)

    def ask(prompt: str, checks: dict[str, Any] | None) -> tuple[dict[str, Any], int]:
        before = world.store.balance(key_id)
        answered = api(world).post("/v1/answers", json={"prompt": prompt, "checks": checks}, headers=headers)
        assert answered.status_code == 200, answered.text
        return answered.json(), before - world.store.balance(key_id)

    plain, cost = ask(AGREE, None)
    failed, same = ask(AGREE, {"one_of": ["secret option"], "minimum": 1, "whole": True})
    assert results(plain["evidence"]) == {"correctness": "unknown"}
    assert results(failed["evidence"]) == {"allowed_answer": "failed", "number_in_range": "passed", "correctness": "unknown"}
    # The market may pick another pair at another price: each job costs what its own providers and fee come to.
    for body, paid in ((plain, cost), (failed, same)):
        assert body["charged"] == paid == sum(line["paid"] for line in body["providers"]) + body["fee"]
    for name in ("answer", "status", "decided_by"):
        assert failed[name] == plain[name]
    assert all(line["paid"] > 0 for line in failed["providers"])

    receipt = api(world).get(f"/v1/receipts/{failed['receipt_id']}", headers=headers)
    assert receipt.json()["evidence"] == failed["evidence"]
    assert "secret option" not in receipt.text  # the hash of the rule only
    assert results(ask(NOBODY, {"whole": True})[0]["evidence"]) == {"number_in_range": "unknown", "correctness": "unknown"}


def test_a_trial_carries_evidence_and_bad_rules_are_refused(world: Market) -> None:
    tried = api(world).post("/v1/try", json={"prompt": AGREE, "checks": {"one_of": ["42"]}})
    assert tried.status_code == 200 and results(tried.json()["evidence"])["allowed_answer"] == "passed"
    for bad in ({"pattern": "(a+)+$"}, {"minimum": 2, "maximum": 1}, {"minimum": "NaN"}, {"one_of": [""]}):
        assert api(world).post("/v1/try", json={"prompt": AGREE, "checks": bad}).status_code == 422
