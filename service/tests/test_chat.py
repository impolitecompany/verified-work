"""Chat turns over HTTP: who gets a turn, what the account pays for it, and what it never pays for.

Provider servers run on localhost from scripted turns; nothing is paid and nothing leaves the machine.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import Market, ProviderSpec, running_market
from vw_client.chat import ChatTerms

from vw_service.app import create_app
from vw_service.chat import ChatMarket, model_id
from vw_service.config import ChatSettings
from vw_service.market_api import MarketRuntime

HI, CALL, BIG, EMPTY = "hi", "use the queue", "write a book", "say nothing"
TOOL = {"type": "function", "function": {"name": "queue", "parameters": {"type": "object", "properties": {}}}}
TURNS = {HI: ("hello", 450_000), CALL: ('CALL queue {"a":1}', 500_000), BIG: ("a book", 90_000_000), EMPTY: ("", 450_000)}
# Cost-plus at the default 20% margin, then the 2% fee: 450 -> 540 + 11, 500 -> 600 + 12.
HI_PRICE, HI_FEE, CALL_PRICE, CALL_FEE = 540, 11, 600, 12


def specs() -> list[ProviderSpec]:
    def spec(name: str, family: str, model: str, operator: str, cost: int, **more: Any) -> ProviderSpec:
        return ProviderSpec(name, family, ("low_cost",), TURNS, cost, model=model, operator=operator, **more)

    return [
        spec("cheap", "openai", "gpt-oss-120b", "OpenRouter", 100_000, chat=ChatTerms()),
        spec("same", "openai", "gpt-oss-120b", "Pluck", 200_000, chat=ChatTerms()),
        spec("kimi", "moonshot", "Kimi K2.6", "Telnyx", 300_000, chat=ChatTerms(tools=False, max_tokens=512)),
        spec("plain", "google", "Gemma 3 27B", "OpenRouter", 50_000),
        spec("indie", "qwen", "Qwen3 235B", "Somebody", 10_000, chat=ChatTerms(), kind="independent"),
        ProviderSpec("top", "anthropic", ("trusted",), TURNS, 5_000_000, model="Claude Sonnet 5.5", operator="Anthropic"),
    ]


def build(market: Market, **chat: Any) -> TestClient:
    settings = replace(market.settings, chat=ChatSettings(**{"enabled": True, "terms_cache_seconds": 0, **chat}))
    market.settings = settings
    app = create_app(settings, market=MarketRuntime(market.relayer, market.caller), store=market.store)
    market.extra["app"] = app
    return TestClient(app)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith",)) as market:
        market.extra["client"] = build(market)
        yield market


def account(market: Market, paid: int = 1_000_000, trial: int = 0) -> tuple[int, dict[str, str]]:
    key_id, raw = market.store.create_key("chat")
    if paid:
        market.store.credit(key_id, paid, "fixture", funding="paid")
    if trial:
        market.store.credit(key_id, trial, "fixture-trial", funding="trial")
    return key_id, {"Authorization": f"Bearer {raw}"}


def ask(market: Market, headers: dict[str, str], text: str = HI, **more: Any) -> Any:
    body = {"model": "auto", "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": text}]} | more
    return market.extra["client"].post("/v1/chat/completions", json=body, headers=headers)


def rows(market: Market) -> list[dict[str, Any]]:
    names = ["id", "status", "provider", "price_micro", "fee_micro", "charged_micro", "cost_nano", "tokens_in", "tokens_out", "attempts", "tools", "hold_micro"]
    with market.store.database.begin(False) as con:
        found = con.execute(f"SELECT {', '.join(names)} FROM chat_turns ORDER BY created_at, id").fetchall()
    return [dict(zip(names, row, strict=True)) for row in found]


def test_models_are_the_chat_providers_the_operator_runs(world: Market) -> None:
    listed = world.extra["client"].get("/v1/models").json()
    assert listed["object"] == "list"
    by_id = {model["id"]: model for model in listed["data"]}
    assert list(by_id) == ["auto", "gpt-oss-120b", "kimi-k2.6"]
    assert by_id["gpt-oss-120b"]["impolite"] | {"size": None} == {
        "name": "gpt-oss-120b", "providers": 2, "operators": ["OpenRouter", "Pluck"], "size": None, "tools": True,
        "max_output_tokens": 4096,
    }  # fmt: skip
    assert by_id["kimi-k2.6"]["impolite"]["tools"] is False and by_id["kimi-k2.6"]["owned_by"] == "moonshot"
    assert by_id["auto"]["impolite"]["providers"] == 3
    assert model_id("Kimi K2.6") == "kimi-k2.6" and model_id("DeepSeek V4 Flash") == "deepseek-v4-flash"


def test_a_turn_goes_to_the_cheapest_provider_and_the_account_pays_its_price_and_the_fee(world: Market) -> None:
    key_id, headers = account(world)
    response = ask(world, headers, temperature=0.1, stream=False, user="someone", max_tokens=100_000)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "chat.completion" and body["id"].startswith("chatcmpl-") and body["model"] == "gpt-oss-120b"
    assert body["choices"] == [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop", "logprobs": None}]
    assert body["usage"] == {"prompt_tokens": 900, "completion_tokens": 5, "total_tokens": 905}
    assert body["impolite"] == {
        "provider": world.providers["cheap"].hex, "operator": "OpenRouter", "model": "gpt-oss-120b",
        "price_usd": "0.000540", "fee_usd": "0.000011", "charged_usd": "0.000551", "attempts": 1,
        "settlement": "account credit; chat turns are not settled at the contract",
    }  # fmt: skip
    assert world.store.balance(key_id) == 1_000_000 - HI_PRICE - HI_FEE
    [row] = rows(world)
    assert row | {"id": 0} == {
        "id": 0, "status": "done", "provider": world.providers["cheap"].hex, "price_micro": HI_PRICE, "fee_micro": HI_FEE,
        "charged_micro": HI_PRICE + HI_FEE, "cost_nano": 450_000, "tokens_in": 900, "tokens_out": 5, "attempts": 1,
        "tools": 0, "hold_micro": 51_000,
    }  # fmt: skip
    # The provider got the conversation and the fields that are passed on; the output limit is its own.
    [sent] = world.providers["cheap"].access.chats
    assert sent["messages"][1] == {"role": "user", "content": HI} and sent["temperature"] == 0.1 and sent["max_tokens"] == 4096
    assert not {"model", "stream", "user", "n"} & set(sent)
    assert not world.providers["same"].access.chats
    # The ledger shows the hold, its return and the charge; nothing else.
    entries = world.store.ledger_entries(key_id)
    assert sorted(amount for _, amount, _ in entries) == [-51_000, -(HI_PRICE + HI_FEE), 51_000, 1_000_000]


def test_a_tool_call_comes_back_whole_and_a_stream_carries_the_same_turn(world: Market) -> None:
    key_id, headers = account(world)
    plain = ask(world, headers, CALL, tools=[TOOL], tool_choice="auto").json()
    call = {"id": "call_1", "type": "function", "function": {"name": "queue", "arguments": '{"a":1}'}}
    assert plain["choices"][0]["message"] == {"role": "assistant", "content": None, "tool_calls": [call]}
    assert plain["choices"][0]["finish_reason"] == "tool_calls"
    assert world.providers["cheap"].access.chats[0]["tools"] == [TOOL]

    streamed = ask(world, headers, CALL, tools=[TOOL], stream=True, stream_options={"include_usage": True})
    assert streamed.status_code == 200 and streamed.headers["content-type"].startswith("text/event-stream")
    lines = [line[6:] for line in streamed.text.splitlines() if line.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    events = [json.loads(line) for line in lines[:-1]]
    assert {event["object"] for event in events} == {"chat.completion.chunk"} and len({event["id"] for event in events}) == 1
    deltas = [event["choices"][0] for event in events[:-1]]
    assert deltas[0]["delta"] == {"role": "assistant", "content": ""}
    assert deltas[1]["delta"] == {"tool_calls": [{"index": 0, **call}]}
    assert deltas[2] == {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
    assert events[-1]["choices"] == [] and events[-1]["usage"]["prompt_tokens"] == 900
    assert events[-1]["impolite"]["charged_usd"] == "0.000612"
    text = ask(world, headers, HI, stream=True)
    chunks = [json.loads(line[6:]) for line in text.text.splitlines() if line.startswith("data: {")]
    assert [c["choices"][0]["delta"] for c in chunks] == [{"role": "assistant", "content": ""}, {"content": "hello"}, {}]
    assert world.store.balance(key_id) == 1_000_000 - 2 * (CALL_PRICE + CALL_FEE) - (HI_PRICE + HI_FEE)


def test_the_next_provider_takes_a_turn_the_first_could_not_and_it_is_charged_once(world: Market) -> None:
    key_id, headers = account(world)
    world.providers["cheap"].access.fail = True
    body = ask(world, headers).json()
    assert body["impolite"]["provider"] == world.providers["same"].hex and body["impolite"]["attempts"] == 2
    assert world.store.balance(key_id) == 1_000_000 - HI_PRICE - HI_FEE
    assert [row["attempts"] for row in rows(world)] == [2]


def test_a_turn_nobody_produced_costs_nothing(world: Market) -> None:
    key_id, headers = account(world)
    for name in ("cheap", "same", "kimi"):
        world.providers[name].access.fail = True
    refused = ask(world, headers)
    assert refused.status_code == 502 and refused.json()["error"]["code"] == "no_turn"
    empty = ask(world, headers, EMPTY)
    assert empty.status_code == 502
    assert world.store.balance(key_id) == 1_000_000
    assert [(row["status"], row["charged_micro"], row["attempts"]) for row in rows(world)] == [("failed", 0, 3), ("failed", 0, 3)]


def test_a_turn_the_model_was_paid_for_and_lost_is_not_tried_again_and_not_free_without_end(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), task_classes=("arith",)) as market:
        market.extra["client"] = build(market, failed_per_key_per_hour=2)
        key_id, headers = account(market)
        first = ask(market, headers, EMPTY)  # the cheapest provider pays 450 and gets an empty turn
        assert first.status_code == 502 and first.json()["error"]["code"] == "no_turn"
        assert len(market.providers["cheap"].access.chats) == 1 and not market.providers["same"].access.chats
        assert ask(market, headers, EMPTY).status_code == 502
        stopped = ask(market, headers)
        assert stopped.status_code == 429 and stopped.json()["error"]["code"] == "too_many_failed_turns"
        assert market.store.balance(key_id) == 1_000_000 and len(rows(market)) == 2
        _, other = account(market)
        assert ask(market, other).status_code == 200  # another account is not held up
        market.clock.advance(3600)
        assert ask(market, headers).status_code == 200
        # The provider was told how long the service still waits, a little under its own limit.
        waited = market.providers["cheap"].access.seconds
        assert all(seconds is not None and 25 < seconds < 27 for seconds in waited)


def test_an_account_runs_a_few_turns_at_once_and_no_more(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), task_classes=("arith",)) as market:
        market.extra["client"] = build(market, concurrent_per_key=2)
        key_id, headers = account(market)
        chat: ChatMarket = market.extra["app"].state.chat
        key = market.store.get_key(key_id)
        assert key is not None
        body = {"messages": [{"role": "user", "content": HI}]}
        first, second = chat.open(key, body), chat.open(key, body)
        busy = ask(market, headers)
        assert busy.status_code == 429 and "2 turns running" in busy.json()["error"]["message"]
        chat.run(first)
        assert ask(market, headers).status_code == 200
        chat.run(second)
        # A request refused after its place was taken gives the place back.
        poor, poor_headers = account(market, paid=100)
        for _ in range(3):
            assert ask(market, poor_headers).status_code == 402
        assert market.store.balance(poor) == 100


def test_a_turn_over_the_limit_is_refused_by_every_provider_before_any_model_is_paid(world: Market) -> None:
    key_id, headers = account(world)
    refused = ask(world, headers, BIG)
    assert refused.status_code == 402 and refused.json()["error"]["code"] == "turn_over_limit"
    assert refused.json()["error"]["max_turn_usd"] == "0.050000"
    assert world.store.balance(key_id) == 1_000_000 and rows(world)[0]["status"] == "failed"


def test_a_small_balance_buys_a_turn_it_covers_and_an_empty_one_buys_none(world: Market) -> None:
    key_id, headers = account(world, paid=600)
    assert ask(world, headers).status_code == 200  # 551 of the 600
    assert world.store.balance(key_id) == 600 - HI_PRICE - HI_FEE and [row["hold_micro"] for row in rows(world)] == [600]
    broke = ask(world, headers)
    assert broke.status_code == 402 and broke.json()["error"]["code"] == "credit_exhausted"
    assert broke.json()["error"]["balance"] == 49
    # 300 covers no turn that costs 551: the providers refuse, and the hold comes back.
    other, other_headers = account(world, paid=300)
    over = ask(world, other_headers)
    assert over.status_code == 402 and over.json()["error"]["code"] == "turn_over_limit"
    assert world.store.balance(other) == 300 and sorted(row["status"] for row in rows(world)) == ["done", "failed"]


def test_trial_credit_pays_for_turns_first(world: Market) -> None:
    key_id, headers = account(world, paid=10_000, trial=1_000)
    assert ask(world, headers).status_code == 200
    current = world.store.get_key(key_id)
    assert current is not None and current.trial_micro == 1_000 - HI_PRICE - HI_FEE and current.paid_micro == 10_000


def test_the_model_asked_for_is_the_model_that_answers(world: Market) -> None:
    _, headers = account(world)
    assert ask(world, headers, model="kimi-k2.6").json()["impolite"]["provider"] == world.providers["kimi"].hex
    assert ask(world, headers, model="impolite/gpt-oss-120b").json()["model"] == "gpt-oss-120b"
    assert ask(world, headers, model="Impolite/Auto").status_code == 200
    assert world.providers["kimi"].access.chats[0]["max_tokens"] == 512
    missing = ask(world, headers, model="gemma-3-27b")
    assert missing.status_code == 404 and missing.json()["error"]["models"] == ["auto", "gpt-oss-120b", "kimi-k2.6"]
    no_tools = ask(world, headers, CALL, model="kimi-k2.6", tools=[TOOL])
    assert no_tools.status_code == 400 and no_tools.json()["error"]["code"] == "tools_not_offered"
    # With tools, 'auto' leaves out the model that takes none even when the others fail.
    world.providers["cheap"].access.fail = world.providers["same"].access.fail = True
    assert ask(world, headers, CALL, tools=[TOOL]).status_code == 502 and len(world.providers["kimi"].access.chats) == 1


def test_requests_that_are_not_chat_turns_are_refused_before_anything_is_held(world: Market) -> None:
    key_id, headers = account(world)
    client = world.extra["client"]
    assert client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": HI}]}).status_code == 401
    picture = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]
    for bad in ({"messages": []}, {"messages": [{"content": "x"}]}, {"messages": "hi"}, {"n": 2}, {"max_tokens": 0},
                {"max_tokens": 8}, {"tools": "queue"}, {"model": 7}, {"messages": picture}, {"temperature": 9},
                {"tool_choice": "always"}, {"response_format": "json"}):  # fmt: skip
        body = {"messages": [{"role": "user", "content": HI}]} | bad
        refused = client.post("/v1/chat/completions", json=body, headers=headers)
        assert refused.status_code == 400 and refused.json()["error"]["code"] == "bad_request", bad
    assert world.store.balance(key_id) == 1_000_000 and not rows(world)


def test_turns_are_limited_per_account(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), task_classes=("arith",)) as market:
        market.extra["client"] = build(market, per_key_per_minute=2)
        _, headers = account(market)
        assert [ask(market, headers).status_code for _ in range(3)] == [200, 200, 429]
        _, other = account(market)
        assert ask(market, other).status_code == 200


def test_a_turn_that_takes_too_long_is_a_timeout_and_is_not_charged(tmp_path: Path) -> None:
    with running_market(tmp_path, specs(), task_classes=("arith",)) as market:
        market.extra["client"] = build(market, turn_seconds=1.5, attempts=1)
        key_id, headers = account(market)
        market.providers["cheap"].access.delay = 4.0
        late = ask(market, headers)
        assert late.status_code == 504 and late.json()["error"]["code"] == "turn_timeout"
        assert market.store.balance(key_id) == 1_000_000 and rows(market)[0]["status"] == "failed"


def test_the_hold_of_a_dead_turn_comes_back_once(world: Market) -> None:
    key_id, _ = account(world)
    chat: ChatMarket = world.extra["app"].state.chat
    key = world.store.get_key(key_id)
    assert key is not None
    turn = chat.open(key, {"messages": [{"role": "user", "content": HI}]})
    assert world.store.balance(key_id) == 1_000_000 - 51_000 and chat.sweep() == 0
    world.clock.advance(400)
    assert chat.sweep() == 1 and chat.sweep() == 0
    assert world.store.balance(key_id) == 1_000_000 and rows(world)[0]["status"] == "released"
    # The turn was only slow, not dead: it finishes, is charged, and the hold is not given back twice.
    done = chat.run(turn)
    assert done["impolite"]["charged_usd"] == "0.000551"
    assert world.store.balance(key_id) == 1_000_000 - HI_PRICE - HI_FEE and rows(world)[0]["status"] == "done"


def test_a_conversation_may_be_longer_than_any_other_request(world: Market) -> None:
    _, headers = account(world)
    client = world.extra["client"]
    long = [{"role": "system", "content": "x" * 700_000}, {"role": "user", "content": HI}]
    assert client.post("/v1/chat/completions", json={"messages": long}, headers=headers).status_code == 200
    assert client.post("/v1/answers", json={"prompt": "x" * 700_000}, headers=headers).status_code == 413
    huge = [{"role": "user", "content": "x" * 2_200_000}]
    assert client.post("/v1/chat/completions", json={"messages": huge}, headers=headers).status_code == 413


def test_info_says_how_chat_is_paid_and_without_the_switch_there_is_no_chat(world: Market, tmp_path: Path) -> None:
    info = world.extra["client"].get("/v1/info").json()["chat"]
    assert info["endpoint"] == "POST /v1/chat/completions" and info["fee_bps"] == 200 and info["max_turn_usd"] == "0.050000"
    assert "not settled at the contract" in info["settlement"]
    off = create_app(
        replace(world.settings, chat=ChatSettings()), market=MarketRuntime(world.relayer, world.caller), store=world.store
    )
    client = TestClient(off)
    assert client.get("/v1/info").json()["chat"] is None and off.state.chat is None
    assert client.get("/v1/models").status_code == 404
    assert client.post("/v1/chat/completions", json={"messages": []}).status_code == 404


def test_nothing_serves_chat_when_no_provider_offers_it(tmp_path: Path) -> None:
    plain = [spec for spec in specs() if spec.chat is None]
    with running_market(tmp_path, plain, task_classes=("arith",)) as market:
        market.extra["client"] = build(market)
        _, headers = account(market)
        assert market.extra["client"].get("/v1/models").json()["data"] == []
        nobody = ask(market, headers)
        assert nobody.status_code == 503 and nobody.json()["error"]["code"] == "chat_unavailable"


class _OneProvider:
    """Stands in for the relayer: one provider that serves chat and answers every turn the same way."""

    def __init__(self, reply: Any) -> None:
        from vw_service.market_store import ProviderRow

        self.row = ProviderRow("0x" + "ab" * 20, "http://provider", ("arith",), ("low_cost",), "openai", "wrapped", "approved", 1, model="gpt-oss-120b")
        self.reply = reply
        self.db = self

    def providers(self, status: str | None = None) -> list[Any]:
        return [self.row]

    def quotes(self, task_class: str) -> dict[str, Any]:
        return {}

    def provider_client(self, row: Any, timeout: float) -> Any:
        return self

    def info(self) -> Any:
        from vw_client.provider_protocol import ProviderInfo

        return ProviderInfo(bytes(20), ("low_cost",), ("arith",), "openai", 1, bytes(20), bytes(20), chat=ChatTerms())

    def chat(self, request: Any, max_price: int, seconds: float | None = None) -> Any:
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("postgres", [False, True])
def test_the_ledger_of_a_turn_is_the_same_on_both_databases(tmp_path: Path, postgres: bool) -> None:
    from conftest import database_url_for_test
    from vw_client.provider_protocol import ChatReply, ProtocolError

    from vw_service.config import Settings
    from vw_service.errors import ApiError
    from vw_service.store import Store

    target = database_url_for_test() if postgres else str(tmp_path / "chat.sqlite3")
    if not target:
        pytest.skip("requires local PostgreSQL")
    clock = [1_800_000_000]
    store = Store(target, clock=lambda: clock[0])
    key_id, _ = store.create_key("chat")
    store.credit(key_id, 100_000, "fixture", funding="paid")
    key = store.get_key(key_id)
    assert key is not None
    relayer = _OneProvider(ChatReply({"role": "assistant", "content": "hello"}, "stop", 900, 5, 540, 450_000))
    settings = Settings(task_classes=("arith",), chat=ChatSettings(enabled=True, terms_cache_seconds=0))
    chat = ChatMarket(settings, store, relayer)  # type: ignore[arg-type]
    ChatMarket(settings, store, relayer)  # type: ignore[arg-type]  # a second copy finds the table there
    body = {"messages": [{"role": "user", "content": HI}]}

    done = chat.run(chat.open(key, body))
    assert done["impolite"]["charged_usd"] == "0.000551" and store.balance(key_id) == 100_000 - 551

    relayer.reply = ProtocolError("no_turn", "", 502)
    with pytest.raises(ApiError) as failed:
        chat.run(chat.open(key, body))
    assert failed.value.code == "no_turn" and store.balance(key_id) == 100_000 - 551

    dead = chat.open(key, body)
    clock[0] += 400
    assert chat.sweep() == 1 and chat.sweep() == 0 and store.balance(key_id) == 100_000 - 551
    relayer.reply = ChatReply({"role": "assistant", "content": "late"}, "stop", 900, 4, 540, 450_000)
    chat.run(dead)  # it was only slow: charged once, and its hold is not given back a second time
    assert store.balance(key_id) == 100_000 - 2 * 551

    relayer.reply = ProtocolError("paid_no_turn", "", 502)
    for _ in range(10):
        with pytest.raises(ApiError):
            chat.run(chat.open(key, body))
    with pytest.raises(ApiError) as stopped:
        chat.open(key, body)
    assert stopped.value.code == "too_many_failed_turns" and store.balance(key_id) == 100_000 - 2 * 551
    with store.database.begin(False) as con:
        statuses = dict(con.execute("SELECT status, COUNT(*) FROM chat_turns GROUP BY status").fetchall())
    assert {name: int(count) for name, count in statuses.items()} == {"done": 2, "failed": 11}
