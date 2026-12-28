"""Per-job billing in market mode: every billed answer and shadow job is a real custodial market job (signed
by the service's caller account, answered by the providers, settled by the relayer on the in-memory
settlement contract). The job's settlement reference and its execution cost from the job's own books (the
MPP payments providers reported for every attempt, the contract's fees, the gas estimate) are recorded beside
its price; the admin report counts settlements. Offline: providers run on localhost with scripted access."""

from __future__ import annotations

import json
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
from vw_service.errors import ApiError
from vw_service.market_api import MarketRuntime
from vw_service.token_vault import TokenCipher

PRICE, GAS = 50_000, 2_000_000  # 0.05 USD per job; 0.002 USD of gas per settlement


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        settings = replace(market.settings, agent_runs_enabled=True, billing=BillingSettings(mode="per_job", job_price_micro=PRICE, gas_nano_per_job=GAS))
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
        settings = replace(market.settings, agent_runs_enabled=True, billing=BillingSettings(mode="per_job", job_price_micro=PRICE, gas_nano_per_job=GAS))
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


def test_agent_caps_actual_prepaid_jobs_and_persists_after_answer_purge(world: Market) -> None:
    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("agent")
    world.store.credit(key, 6 * PRICE, "test", funding="paid")
    request = {"prompt": AGREE, "run_id": "work", "limit_micro": PRICE * 2, "max_step_micro": PRICE}
    headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "work-1"}
    path = "/v1/agent-answers"
    status = "/v1/agent-runs/work"
    assert client.post(path, json=request, headers={"Authorization": headers["Authorization"]}).status_code == 422
    assert client.post(path, json=request, headers={"Idempotency-Key": "no"}).status_code == 401
    assert client.post(path, json=request | {"max_step_micro": PRICE - 1}, headers=headers).status_code == 409
    assert client.get(status, headers=headers).status_code == 404
    assert client.post(path, json=request | {"limit_micro": True}, headers=headers).status_code == 422
    first = client.post(path, json=request, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["charged"] == PRICE
    assert client.post(path, json=request, headers=headers).json() == first.json()
    assert client.post(path, json=request | {"prompt": NOBODY}, headers=headers).status_code == 422
    assert client.get(status, headers=headers).json() == {
        "limit_micro": 2 * PRICE,
        "spent_micro": PRICE,
        "held_micro": 0,
        "remaining_micro": PRICE,
        "paused": False,
        "pause_id": None,
    }
    headers["Idempotency-Key"] = "work-2"
    assert client.post(path, json=request | {"limit_micro": 3 * PRICE}, headers=headers).status_code == 409
    second = client.post(path, json=request, headers=headers)
    assert second.status_code == 200, second.text
    headers["Idempotency-Key"] = "work-3"
    assert client.post(path, json=request, headers=headers).json()["error"]["code"] == "run_limit"
    assert len(costs(world)) == 2
    assert world.store.balance(key) == 4 * PRICE
    _, other = world.store.create_key("other")
    assert client.get(status, headers={"Authorization": f"Bearer {other}"}).status_code == 404
    world.clock.advance(86410)
    world.extra["app"].state.answer_jobs.sweep()
    headers["Idempotency-Key"] = "work-1"
    assert client.post(path, json=request, headers=headers).json()["error"]["code"] == "agent_step_closed"
    assert client.get(status, headers=headers).json()["remaining_micro"] == 0


def test_agent_unresolved_costs_zero(world: Market) -> None:
    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("agent")
    world.store.credit(key, PRICE, "test", funding="paid")
    headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "a1"}
    request = {"prompt": NOBODY, "run_id": "r", "limit_micro": PRICE, "max_step_micro": PRICE}
    result = client.post("/v1/agent-answers", json=request, headers=headers)
    assert result.status_code == 200 and result.json()["charged"] == 0
    assert client.get("/v1/agent-runs/r", headers=headers).json()["remaining_micro"] == PRICE
    assert world.store.balance(key) == PRICE


def test_agent_never_returns_an_uncommitted_success(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    from vw_service import agent_runs
    from vw_service.answer_jobs import STALE_SECONDS

    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("agent")
    world.store.credit(key, PRICE, "test", funding="paid")
    headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "step-1"}
    request = {"prompt": AGREE, "run_id": "r", "limit_micro": PRICE, "max_step_micro": PRICE}

    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated storage interruption")

    with monkeypatch.context() as patch:
        patch.setattr(agent_runs, "finish_in", interrupted)
        result = client.post("/v1/agent-answers", json=request, headers=headers)
    assert result.status_code == 503 and result.json()["error"]["code"] == "run_uncertain"
    assert not costs(world)
    assert client.get("/v1/agent-runs/r", headers=headers).json()["held_micro"] == PRICE
    world.clock.advance(STALE_SECONDS + 1)
    assert world.extra["app"].state.answer_jobs.sweep() == 1
    assert world.store.balance(key) == PRICE
    assert client.get("/v1/agent-runs/r", headers=headers).json()["paused"]
    assert client.post("/v1/agent-answers", json=request, headers=headers).status_code == 409


def test_agent_hundred_steps_refresh_eligibility_and_stop_at_limit(world: Market) -> None:
    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("long-run")
    world.store.credit(key, 101 * PRICE, "test", funding="paid")
    path = "/v1/agent-answers"
    headers = {"Authorization": f"Bearer {raw}"}
    base = {"run_id": "long", "limit_micro": PRICE * 100, "max_step_micro": PRICE}
    for index in range(100):
        prompt = f"task-{index}"
        for provider in world.providers.values():
            provider.access.answers[prompt] = ("42", 100_000)
        vendors = ["openai", "google"] if index < 50 else ["openai", "mistral"]
        step = {**base, "prompt": prompt, "providers": {"vendors": vendors}}
        headers["Idempotency-Key"] = f"long-{index}"
        answer = client.post(path, json=step, headers=headers)
        assert answer.status_code == 200, answer.text
        assert answer.json()["charged"] == PRICE
        if index % 10 == 0:
            assert client.post(path, json=step, headers=headers).json() == answer.json()
        world.clock.advance(400)
    headers["Idempotency-Key"] = "long-100"
    assert client.post(path, json=step, headers=headers).json()["error"]["code"] == "run_limit"
    assert len(costs(world)) == 100 and world.store.balance(key) == PRICE
    assert [world.providers[name].access.calls for name in ("a", "b", "c")] == [100, 50, 50]
    assert client.get("/v1/agent-runs/long", headers=headers).json()["remaining_micro"] == 0


def test_an_agent_step_the_service_cannot_fund_asks_no_provider(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("agent")
    world.store.credit(key, PRICE, "test", funding="paid")
    headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "s-1"}
    request = {"prompt": AGREE, "run_id": "r", "limit_micro": PRICE, "max_step_micro": PRICE}
    for lacking in ("credit_of", "locked_until"):
        with monkeypatch.context() as patch:
            patch.setattr(world.relayer.backend, lacking, lambda *_: 1)
            refused = client.post("/v1/agent-answers", json=request, headers=headers)
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "market_funds_short"
        assert not client.get("/v1/agent-runs/r", headers=headers).json()["paused"] and world.store.balance(key) == PRICE
    assert sum(p.access.calls for p in world.providers.values()) == 0
    assert client.post("/v1/agent-answers", json=request, headers=headers).json()["charged"] == PRICE


def test_an_agent_step_that_fails_after_providers_worked_buys_no_more_work(world: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("agent")
    world.store.credit(key, 2 * PRICE, "test", funding="paid")
    auth = {"Authorization": f"Bearer {raw}"}
    request = {"prompt": AGREE, "run_id": "r", "limit_micro": 2 * PRICE, "max_step_micro": PRICE}

    def step(name: str) -> Any:
        return client.post("/v1/agent-answers", json=request, headers=auth | {"Idempotency-Key": name})

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise ApiError(402, "insufficient_credit", "gone meanwhile")

    with monkeypatch.context() as patch:
        patch.setattr(world.relayer, "admit", refuse)
        failed = step("s-1")
    calls = sum(p.access.calls for p in world.providers.values())
    assert failed.status_code == 402 and calls > 0 and world.store.balance(key) == 2 * PRICE
    for _ in range(2):
        again = step("s-1")
        assert again.json() == failed.json() and again.headers["idempotency-replayed"] == "true"
    assert step("s-2").json()["error"]["code"] == "run_paused"
    assert sum(p.access.calls for p in world.providers.values()) == calls and not costs(world)
    paused = client.get("/v1/agent-runs/r", headers=auth).json()
    assert client.post("/v1/agent-runs/r/resume", json={"pause_id": paused["pause_id"]}, headers=auth).status_code == 200
    assert step("s-2").json()["charged"] == PRICE and step("s-1").json() == failed.json()


def test_a_temporary_error_leaves_the_agent_run_open_and_a_crash_can_be_resumed(
    world: Market, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client: TestClient = world.extra["client"]
    key, raw = world.store.create_key("agent")
    world.store.credit(key, 2 * PRICE, "test", funding="paid")
    auth = {"Authorization": f"Bearer {raw}"}
    request = {"prompt": AGREE, "run_id": "r", "limit_micro": 2 * PRICE, "max_step_micro": PRICE}

    def step(name: str) -> Any:
        return client.post("/v1/agent-answers", json=request, headers=auth | {"Idempotency-Key": name})

    def state() -> Any:
        return client.get("/v1/agent-runs/r", headers=auth).json()

    def broken(error: Exception) -> Any:
        def propose(*args: Any, **kwargs: Any) -> None:
            raise error

        return propose

    with monkeypatch.context() as patch:
        patch.setattr(world.relayer, "propose", broken(ApiError(503, "no_provider_pair", "none now")))
        refused = step("s-1")
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "no_provider_pair"
    assert not state()["paused"] and state()["remaining_micro"] == world.store.balance(key) == 2 * PRICE
    assert step("s-1").json()["charged"] == PRICE  # the same request, once the providers are back

    quiet = TestClient(world.extra["app"], raise_server_exceptions=False)
    with monkeypatch.context() as patch:
        patch.setattr(world.relayer, "propose", broken(RuntimeError("unforeseen")))
        crashed = quiet.post("/v1/agent-answers", json=request, headers=auth | {"Idempotency-Key": "s-2"})
    assert crashed.status_code == 500 and state()["paused"] and world.store.balance(key) == PRICE
    assert step("s-3").json()["error"]["code"] == "run_paused"
    resume = "/v1/agent-runs/r/resume"
    _, other = world.store.create_key("other")
    named = {"pause_id": state()["pause_id"]}
    assert client.post(resume, json=named).status_code == 401
    assert client.post(resume, json=named, headers={"Authorization": f"Bearer {other}"}).status_code == 404 and state()["paused"]
    assert client.post(resume, headers=auth).status_code == 422
    assert client.post(resume, json={"pause_id": "another"}, headers=auth).json()["error"]["code"] == "stale_resume" and state()["paused"]
    caplog.clear()
    for _ in range(2):
        assert client.post(resume, json=named, headers=auth).json() == {
            "limit_micro": 2 * PRICE, "spent_micro": PRICE, "held_micro": 0, "remaining_micro": PRICE, "paused": False, "pause_id": None,
        }  # fmt: skip
    written = [json.loads(r.getMessage()) for r in caplog.records if "agent_run_resume" in r.getMessage()]
    assert [w["outcome"] for w in written] == ["resumed", "not_paused"]
    assert written[0]["key_id"] == key and written[0]["pause_id"] == named["pause_id"] and '"r"' not in json.dumps(written)
    assert step("s-2").json()["error"]["code"] == "agent_step_closed"
    assert step("s-3").json()["charged"] == PRICE and world.store.balance(key) == 0
    # With nothing left in the wallet a closed step still says so, instead of asking for credit.
    assert step("s-2").json()["error"]["code"] == "agent_step_closed"
    assert len(costs(world)) == 2
