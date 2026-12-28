"""The whole market, end to end, without spending anything.

A relayer and five reference provider servers run on localhost (three low-cost models of three
vendor families, a middle rung and a trusted provider), each answering from the recorded model
calls and paying the recorded cost of each call as its upstream cost. The 180 recorded tasks go
through the full signed protocol: signed quotes, selection, signed job authorizations, commit,
exchange of commitments, reveal, the three-rung ladder, settlement batches into the in-memory
mirror of the contract. Skipped when the recorded calls are not on this machine.
"""

from __future__ import annotations

import json
import os
import random
from pathlib import Path
from typing import Any

import pytest
from market_harness import TOKEN, Market, ProviderSpec, running_market
from vw_client.canonical import answer_hash
from vw_client.replay import TRUSTED_MODEL
from vw_client.selection_eval import FAMILIES, MIDDLE_MODEL, load
from vw_client.settlement import half_fee

LOW_COST = ("openai-gpt-oss-120b", "deepseek-v4-flash", "google-gemma-3-27b-it")
BUDGET = 60_000  # base units: 0.06 USD per request at most
STEP_SECONDS = 400  # the clock moves this far between requests, so every request sees fresh quotes


def specs_from_recorded(data: Any, low_cost: tuple[str, ...] = LOW_COST) -> list[ProviderSpec]:
    specs = []
    for model in (*low_cost, MIDDLE_MODEL, TRUSTED_MODEL):
        answers = {
            f"task:{task}": (data.calls.answers[model].get(task, ""), round(data.calls.usd[model].get(task, 0.0) * 1e9))
            for task in data.tasks
        }
        mean_cost = sum(cost for _, cost in answers.values()) // len(answers)
        roles = {MIDDLE_MODEL: ("mid",), TRUSTED_MODEL: ("trusted",)}.get(model, ("low_cost",))
        specs.append(ProviderSpec(model, FAMILIES[model], roles, answers, mean_cost, service=f"recorded:{model}"))
    return specs


def run_recorded_market(tmp_path: Path, seed: int = 0, low_cost: tuple[str, ...] = LOW_COST, **market: Any) -> dict[str, Any]:
    data = load()
    assert data is not None
    order = list(data.tasks)
    random.Random(f"order-{seed}").shuffle(order)
    with running_market(tmp_path, specs_from_recorded(data, low_cost), seed=seed, **market) as world:
        key_id, _ = world.store.create_key("integration")
        world.store.credit(key_id, 100_000_000, "test credit")
        results, floors_held = [], True
        for task in order:
            result = world.relayer.answer_custodial(
                world.caller, f"task:{task}", data.types[task], BUDGET, key_id=key_id, origin="third_party", train=True
            )
            results.append((task, result))
            floors_held = floors_held and bids_cover_expected_cost(world)
            world.clock.advance(STEP_SECONDS)
        world.clock.advance(3_600)
        world.relayer.flush()
        for provider in world.providers.values():
            provider.node.refresh()
        return summarise(world, data, results, key_id) | {"bids_never_below_expected_cost": floors_held}


def bids_cover_expected_cost(world: Market) -> bool:
    """Every provider's standing bid, net of its half of the fee, covers its expected cost per paid job."""
    for provider in world.providers.values():
        bid = provider.node.bid
        for task_class in provider.node.task_classes:
            price = bid.price(task_class)
            if (price - half_fee(price, bid.fee_bps)) * 1_000 < bid.expected_cost_nano(task_class):
                return False
    return True


def summarise(world: Market, data: Any, results: list[tuple[int, Any]], key_id: int) -> dict[str, Any]:
    jobs = len(results)
    backend = world.backend
    charged = sum(result.charged for _, result in results)
    correct = sum(result.answer_hash == "0x" + answer_hash(data.truth[task]).hex() for task, result in results)
    providers = {}
    for name, provider in world.providers.items():
        revenue = backend.credit_of(TOKEN, provider.address)
        cost_nano = provider.node.spent_nano
        providers[name] = {
            "role": "trusted" if name == TRUSTED_MODEL else "middle" if name == MIDDLE_MODEL else "low_cost",
            "upstream_calls": provider.access.calls,
            "upstream_cost_usd": cost_nano / 1e9,
            "revenue_usd": revenue / 1e6,
            "profit_usd": revenue / 1e6 - cost_nano / 1e9,
            "final_bids": {c: provider.node.bid.price(c) for c in provider.node.task_classes},
            "pass_rate": {c: float(provider.node.bid.pass_rate(c)) for c in provider.node.task_classes},
        }
    # A failed preparation can be missing from the relayer's records. Check each
    # usable purchase and every reported reference against the simulated upstream.
    purchases = {
        (provider.hex, ref): item
        for provider in world.providers.values()
        for ref, item in provider.access.purchases.items()
    }
    with world.store.database.begin(False) as con:
        rows = con.execute("SELECT provider, reference, amount FROM market_upstream WHERE confirmed = 1").fetchall()
    reported = {(provider, ref) for provider, ref, _ in rows}
    assert all(purchases[provider, ref][0] == int(amount) for provider, ref, amount in rows)
    assert all(key in reported for key, (_, usable) in purchases.items() if usable)
    stats = world.market_store.stats()["all"]["third_party"]
    assert stats["upstream_mpp_payments_total"] == {
        "payments": len(reported),
        "value": sum(purchases[key][0] for key in reported),
    }
    return {
        "jobs": jobs,
        "status": {s: sum(r.status == s for _, r in results) for s in ("agreed", "resolved", "no_answer")},
        "ladder": {
            "middle_decided": sum(r.decided_by == "mid" for _, r in results),
            "went_to_trusted": sum(r.decided_by == "trusted" for _, r in results),
        },
        "accuracy": correct / jobs,
        "model_cost_per_job_usd": sum(p["upstream_cost_usd"] for p in providers.values()) / jobs,
        "caller_charged_per_job_usd": charged / 1e6 / jobs,
        "relayer_fee_total_usd": backend.credit_of(TOKEN, world.treasury.address) / 1e6,
        "providers": providers,
        "caller_credit_spent": 10**12 - backend.credit_of(TOKEN, world.caller.address),
        "charged_total": charged,
        "key_balance": world.store.balance(key_id),
        "total_credit": backend.total_credit(TOKEN),
        "treasury": backend.credit_of(TOKEN, world.treasury.address),
        "provider_credit": sum(backend.credit_of(TOKEN, p.address) for p in world.providers.values()),
        "stats_third_party": stats,
        "settled_rows": stats["jobs_settled"],
    }


@pytest.mark.skipif(load() is None, reason="the recorded model calls are not on this machine")
def test_180_recorded_tasks_through_the_signed_protocol(tmp_path: Path) -> None:
    report = run_recorded_market(tmp_path, seed=0)
    out = os.environ.get("VW_MARKET_REPORT")
    if out:
        Path(out).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")

    # Every task got through, and the books balance to the unit.
    assert report["jobs"] == 180 and sum(report["status"].values()) == 180
    assert report["caller_credit_spent"] == report["charged_total"]
    assert report["charged_total"] == report["provider_credit"] + report["treasury"]
    assert report["total_credit"] == 10**12
    assert report["key_balance"] == 100_000_000 - report["charged_total"]

    # The relayer's own records say the same as the settlement backend.
    stats = report["stats_third_party"]
    assert stats["value_settled"] == report["charged_total"]
    assert stats["jobs_settled"] == 180
    assert stats["jobs_agreed"] == report["status"]["agreed"]
    assert stats["distinct_callers"] == 1 and stats["distinct_providers_paid"] == {"wrapped": 5, "independent": 0}

    # The ladder was used, and the result is at least as good as the trusted model alone (97.2% on these tasks).
    assert report["ladder"]["middle_decided"] > 0 and report["ladder"]["went_to_trusted"] > 0
    assert report["accuracy"] >= 0.972
    assert report["model_cost_per_job_usd"] < 0.0054  # cheaper than asking the trusted model every time

    # Each answer was bought once per request, and no standing bid ever fell below expected cost.
    for name, provider in report["providers"].items():
        assert provider["upstream_calls"] <= 180, name
    assert report["bids_never_below_expected_cost"]
    low_cost = [p for p in report["providers"].values() if p["role"] == "low_cost"]
    assert all(p["upstream_calls"] > 0 for p in low_cost)
