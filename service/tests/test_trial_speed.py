"""A free trial has somebody watching it: slow providers are not waited for, and it ends within its limit."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import Market, ProviderSpec, running_market
from vw_client.provider_server import ModelReply

from vw_service.app import create_app
from vw_service.market_api import TRIAL_BUCKET, MarketRuntime

TASK = "17 + 25"
ANSWERS = {"a": "42", "b": "42", "c": "42", "mid": "42", "top": "42"}


@contextmanager
def market(tmp_path: Path, answers: dict[str, str], slow: tuple[str, ...], **changes: Any) -> Iterator[Market]:
    """Providers that answer at once, except the `slow` ones, which hold their answer until the test ends."""
    specs = [
        ProviderSpec(
            name, f"family-{name}", {"mid": ("mid",), "top": ("trusted",)}.get(name, ("low_cost",)),
            {TASK: (text, cost)}, cost,
        )
        for (name, text), cost in zip(answers.items(), (100_000, 110_000, 120_000, 400_000, 4_000_000), strict=True)
    ]  # fmt: skip
    with running_market(tmp_path, specs, task_classes=("arith",), **changes) as world:
        gate = threading.Event()
        for name in slow:
            access = world.providers[name].access
            answer = access.answer

            def late(prompt: str, task_class: str, answer: Any = answer) -> ModelReply:
                gate.wait(20)
                return answer(prompt, task_class)  # type: ignore[no-any-return]

            access.answer = late  # type: ignore[method-assign]
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        world.extra["client"] = client
        try:
            yield world
        finally:
            gate.set()


def run(world: Market) -> tuple[dict[str, Any], int, float]:
    began = time.monotonic()
    response = world.extra["client"].post("/v1/try", json={"prompt": TASK, "task_class": "arith"})
    return response.json(), response.status_code, time.monotonic() - began


@pytest.mark.parametrize("slow", ["a", "b", "c"])
def test_a_trial_goes_on_with_the_first_two_answers(tmp_path: Path, slow: str) -> None:
    with market(tmp_path, ANSWERS, (slow, "mid", "top")) as world:
        body, status, took = run(world)
        assert status == 200 and (body["status"], body["answer"], body["decided_by"]) == ("agreed", "42", "low_cost")
        assert world.providers[slow].hex not in {line["provider"] for line in body["providers"]}
        assert took < 5
        with world.market_store._db.begin(False) as con:
            rows = dict(con.execute("SELECT provider, ready FROM market_prepares").fetchall())
        assert rows[world.providers[slow].hex] is None  # asked, and had not said when the run ended


def test_a_split_pair_is_decided_by_the_mid_provider_that_started_with_it(tmp_path: Path) -> None:
    with market(tmp_path, {**ANSWERS, "b": "41"}, ("c", "top")) as world:
        body, status, took = run(world)
        assert status == 200 and (body["answer"], body["decided_by"]) == ("42", "mid") and took < 5
        assert world.providers["mid"].access.calls == 1  # the early answer is the one used, not bought twice
        assert world.providers["top"].access.calls == 0


def test_a_late_mid_provider_is_passed_over_for_the_last_rung(tmp_path: Path) -> None:
    with market(tmp_path, {**ANSWERS, "b": "41"}, ("c", "mid")) as world:
        body, status, took = run(world)
        assert status == 200 and (body["answer"], body["decided_by"]) == ("42", "trusted")
        assert took < 6 and world.providers["top"].access.calls == 1


def test_a_trial_nobody_answers_in_time_ends_and_still_counts_as_spend(tmp_path: Path) -> None:
    with market(tmp_path, ANSWERS, ("a", "b", "c"), trial_seconds=3.0) as world:
        body, status, took = run(world)
        assert status == 504 and body["error"]["code"] == "trial_too_slow" and took < 3.5
        assert world.store.spend_today(TRIAL_BUCKET) > 0


def test_a_late_last_rung_ends_the_trial_without_an_answer(tmp_path: Path) -> None:
    with market(tmp_path, {**ANSWERS, "b": "41"}, ("c", "mid", "top"), trial_seconds=4.0) as world:
        body, status, took = run(world)
        assert status == 200 and body["status"] == "no_answer" and took < 5


def test_the_spend_of_a_trial_covers_the_providers_it_did_not_use(tmp_path: Path) -> None:
    with market(tmp_path, ANSWERS, ()) as world:
        assert run(world)[1] == 200
        asked = sum(world.relayer.quotes("arith")[world.providers[n].hex][1].price for n in ("a", "b", "c", "mid"))
        assert world.store.spend_today(TRIAL_BUCKET) >= asked * 1_000


def test_without_a_limit_a_trial_asks_only_the_pair(tmp_path: Path) -> None:
    with market(tmp_path, ANSWERS, (), trial_seconds=0) as world:
        body, status, _ = run(world)
        assert status == 200 and body["status"] == "agreed"
        assert sum(world.providers[n].access.calls for n in ANSWERS) == 2


def crowd(tmp_path: Path, prices: dict[str, int], families: dict[str, str], **changes: Any) -> Any:
    specs = [
        ProviderSpec(n, families[n], {"mid": ("mid",), "top": ("trusted",)}.get(n, ("low_cost",)), {TASK: ("42", p)}, p)
        for n, p in prices.items()
    ]
    return running_market(tmp_path, specs, task_classes=("arith",), **changes)


def test_a_trial_asks_the_cheapest_of_different_families_and_one_other(tmp_path: Path) -> None:
    low = {f"p{i}": 100_000 + 50_000 * i for i in range(8)}
    families = {n: f"family-{n}" for n in (*low, "mid", "top")} | {"p1": "family-p0"}  # p0 and p1 share a vendor
    with crowd(tmp_path, {**low, "mid": 900_000, "top": 4_000_000}, families, trial_fanout=4) as world:
        names = {world.providers[n].hex: n for n in low}
        candidates = {a: entry for a, entry in world.relayer.quotes("arith").items() if a in names}
        lasts = set()
        for _ in range(200):
            asked = [names[a] for a in world.relayer._shortlist(candidates, ())]
            assert len(asked) == 4 and {"p0", "p2", "p3"} < set(asked)
            lasts |= set(asked) - {"p0", "p2", "p3"}
        assert lasts == {"p1", "p4", "p5", "p6", "p7"}  # everybody gets a turn
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        assert client.post("/v1/try", json={"prompt": TASK, "task_class": "arith"}).json()["answer"] == "42"
        assert sum(world.providers[n].access.calls for n in low) <= 4


def test_a_provider_that_hangs_on_its_quote_does_not_hold_up_the_others(tmp_path: Path) -> None:
    prices = {"a": 100_000, "b": 110_000, "c": 120_000, "top": 4_000_000}
    with crowd(tmp_path, prices, {n: n for n in prices}, quote_seconds=0.5, quote_cache_seconds=30) as world:
        gate, node, calls = threading.Event(), world.providers["c"].node, []
        quote = node.quote

        def hang(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            gate.wait(10)
            return quote(*args, **kwargs)

        node.quote = hang  # type: ignore[method-assign]
        try:
            for limit in (1.5, 0.3):  # it is waited for once, then left alone for a while
                began = time.monotonic()
                quotes = world.relayer.quotes("arith")
                assert time.monotonic() - began < limit
                assert set(quotes) == {world.providers[n].hex for n in ("a", "b", "top")}
            assert len(calls) == 1
            world.clock.advance(31)
            assert len(world.relayer.quotes("arith")) == 3 and len(calls) == 2
        finally:
            gate.set()


def test_a_quote_request_that_never_ends_is_not_started_again(tmp_path: Path) -> None:
    prices = {"a": 100_000, "b": 110_000, "c": 120_000, "top": 4_000_000}
    with crowd(tmp_path, prices, {n: n for n in prices}, quote_seconds=0.3) as world:
        gate, calls, relayer = threading.Event(), [], world.relayer
        ask = relayer._quote

        def drip(row: Any, task_class: str) -> Any:  # a reply sent byte by byte: no HTTP timeout ends it
            if row.address == world.providers["c"].hex:
                calls.append(1)
                gate.wait(20)
            return ask(row, task_class)

        relayer._quote = drip  # type: ignore[method-assign]
        try:
            for _ in range(3):
                assert len(relayer.quotes("arith")) == 3
            assert len(calls) == 1
            gate.set()
            relayer._quote_asks[world.providers["c"].hex, "arith"].result(5)
            assert len(relayer.quotes("arith")) == 4  # and it is back once it answers
        finally:
            gate.set()


def test_a_trial_whose_providers_have_no_answer_does_not_go_on_to_buy_from_the_rest(tmp_path: Path) -> None:
    low = {f"p{i}": 100_000 + 50_000 * i for i in range(8)}
    prices = {**low, "mid": 900_000, "top": 4_000_000}
    with crowd(tmp_path, prices, {n: n for n in prices}, trial_fanout=3) as world:
        for name in low:
            world.providers[name].access.answers.clear()
        client = TestClient(create_app(world.settings, market=MarketRuntime(world.relayer, world.caller), store=world.store))
        client.post("/v1/try", json={"prompt": TASK, "task_class": "arith"})
        assert sum(world.providers[n].access.calls > 0 for n in low) == 3
