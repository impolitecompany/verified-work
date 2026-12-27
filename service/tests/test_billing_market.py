"""Per-job billing in market mode: every billed answer and shadow job is a real custodial market job (signed
by the service's caller account, answered by the providers, settled by the relayer on the in-memory
settlement contract). The job's settlement reference and its execution cost from the job's own books (the
MPP payments providers reported for every attempt, the contract's fees, the gas estimate) are recorded beside
its price; the admin report counts settlements. Offline: providers run on localhost with scripted access."""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import Market, running_market
from test_market_api import AGREE, NOBODY, SPLIT_MID_WRONG, specs

from vw_service.app import create_app
from vw_service.config import BillingSettings
from vw_service.market_api import MarketRuntime
from vw_service.token_vault import TokenCipher

PRICE, GAS = 50_000, 2_000_000  # 0.05 USD per job; 0.002 USD of gas per settlement


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        settings = replace(market.settings, billing=BillingSettings(mode="per_job", job_price_micro=PRICE, gas_nano_per_job=GAS))
        app = create_app(
            settings, market=MarketRuntime(market.relayer, market.caller), store=market.store,
            data_cipher=TokenCipher(bytes(range(32))), benchmark=None,
        )  # fmt: skip
        market.extra["client"] = TestClient(app)
        market.extra["app"] = app
        yield market


def costs(world: Market) -> list[dict[str, Any]]:
    with world.store.database.begin(False) as con:
        rows = con.execute(
            "SELECT receipt_id, kind, price_micro, model_nano, fee_micro, gas_nano, cost_nano, settlement_ref, attempts"
            " FROM job_costs ORDER BY created_at"
        ).fetchall()
    keys = ("receipt_id", "kind", "price", "model_nano", "fee", "gas", "cost", "settlement_ref", "attempts")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def test_a_billed_answer_is_a_settled_market_job_with_its_cost_recorded(world: Market) -> None:
    client: TestClient = world.extra["client"]
    key_id, raw = world.store.create_key("customer")
    world.store.credit(key_id, 1_000_000, "test", funding="paid")
    auth = {"Authorization": f"Bearer {raw}"}

    answered = client.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=auth)
    assert answered.status_code == 200, answered.text
    body = answered.json()
    assert body["answer"] == "42" and body["charged"] == PRICE and body["pricing"] == "per_job"
    assert world.store.balance(key_id) == 1_000_000 - PRICE  # the customer pays the price, not the market's charge
    split = client.post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=auth).json()
    assert split["answer"] == "42" and split["charged"] == PRICE and split["decided_by"] == "trusted"
    nothing = client.post("/v1/answers", json={"prompt": NOBODY, "task_class": "arith"}, headers=auth).json()
    assert nothing["charged"] == 0 and world.store.balance(key_id) == 1_000_000 - 2 * PRICE

    rows = costs(world)
    assert [row["receipt_id"] for row in rows] == [body["receipt_id"], split["receipt_id"]]
    for row in rows:
        # A settled job: its key on the settlement contract, the providers' reported MPP spend, the fee, the gas.
        assert row["settlement_ref"] and str(row["settlement_ref"]).startswith("0x")
        assert row["model_nano"] > 0 and row["fee"] > 0 and row["gas"] == GAS
        assert row["cost"] == row["model_nano"] + row["fee"] * 1000 + row["gas"]

    world.clock.advance(3_600)
    world.relayer.flush()
    report = world.extra["app"].state.billing.report(0)
    assert report["totals"]["jobs"] == 2 and sum(report["settlement"].values()) == 2


def test_a_shadow_job_runs_as_a_settled_market_job(world: Market) -> None:
    client: TestClient = world.extra["client"]
    key_id, raw = world.store.create_key("customer")
    world.store.credit(key_id, 1_000_000, "test", funding="paid")
    auth = {"Authorization": f"Bearer {raw}"}
    accepted = client.post("/v1/shadow", json={"task": SPLIT_MID_WRONG, "their_answer": "41", "task_class": "arith"}, headers=auth)
    assert accepted.status_code == 202, accepted.text
    deadline = time.monotonic() + 30
    while True:
        done = client.get(accepted.json()["status_url"], headers=auth).json()
        if done["status"] not in ("queued", "running") or time.monotonic() > deadline:
            break
        time.sleep(0.02)
    assert done["status"] == "done" and done["agree"] is False and done["our_answer"] == "42"
    assert done["receipt_id"] and done["settlement_ref"] and done["decided_by"] == "trusted"
    row = costs(world)[0]
    assert row["kind"] == "shadow" and row["settlement_ref"] == done["settlement_ref"] and row["model_nano"] > 0


def test_an_escalated_market_job_past_the_deadline_is_polled_and_billed_once(tmp_path: Path) -> None:
    """The trusted provider takes longer than the wait: the request answers 202, the job runs on and settles,
    and the poll returns the body the request would have returned. One price, however often it is polled."""
    import threading

    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        settings = replace(
            market.settings, answer_wait_seconds=0.3, billing=BillingSettings(mode="per_job", job_price_micro=PRICE)
        )
        client = TestClient(create_app(
            settings, market=MarketRuntime(market.relayer, market.caller), store=market.store,
            data_cipher=TokenCipher(bytes(range(32))), benchmark=None,
        ))  # fmt: skip
        gate, access = threading.Event(), market.providers["top"].access
        answer = access.answer

        def slow(prompt: str, task_class: str) -> Any:
            assert gate.wait(30)
            return answer(prompt, task_class)

        access.answer = slow  # type: ignore[method-assign]
        key_id, raw = market.store.create_key("customer")
        market.store.credit(key_id, 1_000_000, "test", funding="paid")
        auth = {"Authorization": f"Bearer {raw}"}
        pending = client.post("/v1/answers", json={"prompt": SPLIT_MID_WRONG, "task_class": "arith"}, headers=auth)
        assert pending.status_code == 202, pending.text
        url = pending.json()["poll_url"]
        assert client.get(url, headers=auth).status_code == 202
        assert market.store.balance(key_id) == 1_000_000 - PRICE and costs(market) == []
        gate.set()
        deadline = time.monotonic() + 30
        while (done := client.get(url, headers=auth)).status_code == 202 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert done.status_code == 200, done.text
        body = done.json()
        assert body["answer"] == "42" and body["decided_by"] == "trusted" and body["charged"] == PRICE
        assert client.get(url, headers=auth).json() == body
        assert market.store.balance(key_id) == 1_000_000 - PRICE
        assert [row["receipt_id"] for row in costs(market)] == [body["receipt_id"]]
        # Anybody else's key cannot read it.
        _, other = market.store.create_key("someone else")
        assert client.get(url, headers={"Authorization": f"Bearer {other}"}).status_code == 404


def test_a_rejected_job_gives_back_nothing_its_key_was_never_debited(world: Market) -> None:
    """A job that a sweep ended before it finished: its hold went back then, and no price was recorded. When the
    contract later refuses its settlement, the relayer must not credit a charge that nobody paid."""
    key_id, _ = world.store.create_key("customer")
    world.store.credit(key_id, 1_000_000, "test", funding="paid")
    world.relayer.market = replace(world.relayer.market, flush_inline=False)
    budget = world.relayer.worst_case("arith")
    result = world.relayer.answer_custodial(world.caller, AGREE, "arith", budget, key_id=key_id, origin="third_party", debit=False)
    assert result.charged > 0 and costs(world) == []
    world.backend.set_fee_bps(300)  # the contract will refuse the job
    assert world.relayer.flush()["rejected"] == 1
    assert world.store.balance(key_id) == 1_000_000
    assert not [ref for _, _, ref in world.store.ledger_entries(key_id) if ref.startswith("refund:")]


@pytest.mark.parametrize("path", ["answers", "shadow"])
def test_a_settlement_refused_during_the_request_gives_the_price_back_once(world: Market, path: str) -> None:
    """The flush inside the request refuses the job before its price is recorded."""
    client: TestClient = world.extra["client"]
    key_id, raw = world.store.create_key("customer")
    world.store.credit(key_id, 1_000_000, "test", funding="paid")
    auth = {"Authorization": f"Bearer {raw}"}
    flush = world.relayer.flush

    def raise_the_fee(*args: Any, **kwargs: Any) -> Any:
        world.backend.set_fee_bps(300)  # after the caller signed: the contract will refuse the job
        return flush(*args, **kwargs)

    world.relayer.flush = raise_the_fee  # type: ignore[method-assign]
    body = {"prompt": AGREE} if path == "answers" else {"task": AGREE, "their_answer": "42"}
    sent = client.post(f"/v1/{path}", json=body | {"task_class": "arith"}, headers=auth)
    assert sent.status_code in (200, 202), sent.text
    deadline = time.monotonic() + 20
    while not costs(world) and time.monotonic() < deadline:
        time.sleep(0.02)
    (row,) = costs(world)
    jobs = world.market_store.proofs(row["receipt_id"])["jobs"]
    assert [job["settlement_status"] for job in jobs] == ["rejected"]
    world.relayer.flush()
    refunds = [ref for _, _, ref in world.store.ledger_entries(key_id) if ref.startswith("refund:")]
    assert world.store.balance(key_id) == 1_000_000 and refunds == [f"refund:{row['receipt_id']}"]


def test_a_retried_market_answer_is_one_settled_job(world: Market) -> None:
    client: TestClient = world.extra["client"]
    key_id, raw = world.store.create_key("retry")
    world.store.credit(key_id, 5 * PRICE, "test", funding="paid")
    headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "order-1"}
    sent = [client.post("/v1/answers", json={"prompt": AGREE}, headers=headers) for _ in range(3)]
    assert [r.status_code for r in sent] == [200] * 3 and sent[0].json() == sent[1].json() == sent[2].json()
    assert world.store.balance(key_id) == 4 * PRICE and len(costs(world)) == 1
    other = client.post("/v1/answers", json={"prompt": AGREE, "providers": {"sizes": ["small"]}}, headers=headers)
    assert other.status_code == 422, other.text


@pytest.mark.parametrize("path", ["answers", "shadow"])
def test_a_prepaid_job_never_takes_a_pair_that_asks_more_than_its_price(tmp_path: Path, path: str) -> None:
    much = 1_000 * (PRICE + 10_000)  # nano-dollars: more than a whole job brings in
    dear = [
        replace(s, initial_cost_nano=much, answers={p: (text, much) for p, (text, _) in s.answers.items()}) if s.name == "c" else s
        for s in specs()
    ]
    with running_market(tmp_path, dear, task_classes=("arith",)) as market:
        settings = replace(market.settings, billing=BillingSettings(mode="per_job", job_price_micro=PRICE, gas_nano_per_job=GAS))
        app = create_app(
            settings, market=MarketRuntime(market.relayer, market.caller), store=market.store,
            data_cipher=TokenCipher(bytes(range(32))), benchmark=None,
        )  # fmt: skip
        client = TestClient(app)
        key_id, raw = market.store.create_key("capped")
        market.store.credit(key_id, 20 * PRICE, "test", funding="paid")
        auth = {"Authorization": f"Bearer {raw}"}
        body = {"prompt": AGREE} if path == "answers" else {"task": AGREE, "their_answer": "42"}
        for _ in range(6):  # untried providers are taken at random: without the cap the dear one comes up
            sent = client.post(f"/v1/{path}", json=body, headers=auth)
            assert sent.status_code in (200, 202), sent.text
        deadline = time.monotonic() + 20
        while len(costs(market)) < 6 and time.monotonic() < deadline:
            time.sleep(0.05)
        with market.store.database.begin(False) as con:
            pairs = con.execute("SELECT provider_a, provider_b FROM market_jobs").fetchall()
        assert len(pairs) == 6 and len({frozenset(p) for p in pairs}) == 1, pairs


def test_the_selector_prices_a_split_with_both_judges(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    from vw_service import relayer as module

    seen: list[Any] = []
    real = module.select_pair_by_agreement
    monkeypatch.setattr(module, "select_pair_by_agreement", lambda *a, **k: seen.append(k["trusted_cost"]) or real(*a, **k))
    quotes = world.relayer.quotes("arith")
    middle, top = world.relayer._rungs(quotes)
    assert middle is not None
    fee = world.relayer.backend.fee_bps()
    world.relayer.propose(world.caller.address, AGREE, "arith", 1_000_000_000)
    monkeypatch.setattr(world.relayer.db, "split_deciders", lambda _: (13, 7))
    world.relayer.propose(world.caller.address, AGREE, "arith", 1_000_000_000)
    mid_cost, top_cost = module.charge_for(middle.price, fee), module.charge_for(top.price, fee)
    assert seen[0] == mid_cost + Fraction(1, 2) * top_cost and seen[-1] == mid_cost + Fraction(8, 22) * top_cost
