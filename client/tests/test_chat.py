"""Chat turns: the request that is passed on, the turn that is read back, its price, and the provider's limits."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from test_market_provider import ADDRESS, KEYS, LIMITS, TOKEN, Clock, FakeService, Market, access_for

from vw_client.bids import StandingBid
from vw_client.chat import ChatRefused, ChatResult, ChatTerms, chat_body, output_tokens, read_chat
from vw_client.mpp_access import SpendLimits
from vw_client.provider_lineup import provider_config
from vw_client.provider_protocol import ProtocolError, ProviderClient, ProviderInfo
from vw_client.provider_server import (
    ModelFailure,
    OpenAICompatibleAccess,
    ProviderError,
    ProviderNode,
    RecordedAccess,
    TurnBusy,
    TurnOverLimit,
    TurnTooLate,
    create_provider_app,
)

CHAT_LIMITS = SpendLimits(daily_cap=2_000, per_call_max=500, session_deposit_cap=1_000, chat_daily_cap=900)
TOOL = {"type": "function", "function": {"name": "queue", "parameters": {"type": "object", "properties": {}}}}
ASK = {"messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "what is next?"}]}


DEFAULT_TERMS = ChatTerms()


def chat_node(answers: dict[str, tuple[str, int]], terms: ChatTerms | None = DEFAULT_TERMS, **changes: Any) -> ProviderNode:
    market = Market({})
    return ProviderNode(
        signer=KEYS["a"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="a",
        access=RecordedAccess(answers), bid=StandingBid(200, 100_000), clock=Clock(), allow_unfunded_jobs=True,
        chat=terms, **changes,
    )  # fmt: skip


def test_only_the_named_fields_of_a_request_are_passed_on() -> None:
    request = ASK | {
        "model": "theirs", "n": 4, "stream": True, "user": "someone", "temperature": 0.2, "tools": [TOOL],
        "tool_choice": "auto", "max_tokens": 300,
    }  # fmt: skip
    body = chat_body(request, model="ours", max_tokens=output_tokens(request, 4096), extra={"provider": {"sort": "price"}})
    assert body == {
        "provider": {"sort": "price"}, "model": "ours", "max_tokens": 300, "messages": ASK["messages"],
        "temperature": 0.2, "tools": [TOOL], "tool_choice": "auto",
    }  # fmt: skip
    # Without tools there is nothing to choose among, and a service may refuse a bare tool_choice.
    assert "tool_choice" not in chat_body(ASK | {"tool_choice": "auto"}, model="ours", max_tokens=10)
    other = chat_body(ASK, model="ours", max_tokens=10, token_field="max_completion_tokens", extra={"model": "x"})
    assert other["model"] == "ours" and other["max_completion_tokens"] == 10 and "max_tokens" not in other


def test_the_output_limit_is_what_was_asked_and_never_above_the_providers() -> None:
    assert output_tokens({}, 4096) == 2048
    assert output_tokens({"max_tokens": 100_000}, 4096) == 4096
    assert output_tokens({"max_completion_tokens": 64, "max_tokens": 900}, 4096) == 64
    assert output_tokens({"max_tokens": 16}, 4096) == 16
    for bad in (0, -1, 15, "10", True, 1.5):  # under 16 a model is paid and can say nothing
        with pytest.raises(ChatRefused):
            output_tokens({"max_tokens": bad}, 4096)
    for messages in (None, [], "hello", [{"content": "no role"}], [{"role": "owner", "content": "x"}]):
        with pytest.raises(ChatRefused):
            chat_body({"messages": messages}, model="m", max_tokens=1)


def test_a_request_a_models_service_would_refuse_after_payment_is_refused_before_it() -> None:
    picture = [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]
    bad: list[dict[str, Any]] = [
        {"messages": [{"role": "user", "content": picture}]},
        {"messages": [{"role": "user", "content": 7}]},
        {"messages": [{"role": "assistant", "content": None, "tool_calls": "queue"}]},
        {"messages": [{"role": "tool", "content": "done", "tool_call_id": 3}]},
        {"tools": "queue"}, {"tools": [{"type": "function"}]}, {"tools": [{"type": "function", "function": {"name": ""}}]},
        {"tools": [{"type": "function", "function": {"name": "q", "parameters": "none"}}]}, {"tools": [TOOL] * 129},
        {"tool_choice": "always"}, {"tool_choice": {"type": "function"}}, {"temperature": 3}, {"temperature": "hot"},
        {"top_p": 1.5}, {"top_p": True}, {"presence_penalty": -3}, {"stop": ["a", "b", "c", "d", "e"]}, {"stop": 4},
        {"seed": 1.5}, {"parallel_tool_calls": "yes"}, {"response_format": "json"}, {"response_format": {"type": "xml"}},
    ]  # fmt: skip
    for changes in bad:
        with pytest.raises(ChatRefused):
            chat_body(ASK | changes, model="m", max_tokens=100)
    good = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "function", "function": {"name": "queue", "arguments": "{}"}}]},
            {"role": "tool", "content": "done", "tool_call_id": "c"},
        ],
        "tools": [TOOL], "tool_choice": {"type": "function", "function": {"name": "queue"}}, "temperature": 0, "top_p": 1,
        "stop": ["\n"], "seed": 7, "parallel_tool_calls": False, "response_format": {"type": "json_object"},
    }  # fmt: skip
    assert chat_body(good, model="m", max_tokens=100)["seed"] == 7


def test_only_what_was_checked_reaches_the_models_service() -> None:
    call = {"id": "c", "type": "function", "function": {"name": "queue", "arguments": "{}", "extra": 1}, "index": 0}
    request = {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi", "image_url": {"url": "https://example.com"}}], "attachments": ["x"]},
            {"role": "assistant", "content": None, "tool_calls": [call], "audio": {"id": "a"}},
            {"role": "tool", "content": "done", "tool_call_id": "c", "cache_control": {"type": "ephemeral"}},
        ],
        "tools": [{"type": "function", "function": {"name": "queue", "parameters": {"type": "object"}, "hidden": True}, "cache": 1}],
        "tool_choice": {"type": "function", "function": {"name": "queue", "x": 1}, "y": 2},
        "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": {"type": "object"}, "z": 1}},
    }  # fmt: skip
    body = chat_body(request, model="m", max_tokens=100)
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "function", "function": {"name": "queue", "arguments": "{}"}}]},
        {"role": "tool", "content": "done", "tool_call_id": "c"},
    ]  # fmt: skip
    assert body["tools"] == [{"type": "function", "function": {"name": "queue", "parameters": {"type": "object"}}}]
    assert body["tool_choice"] == {"type": "function", "function": {"name": "queue"}}
    assert body["response_format"] == {"type": "json_schema", "json_schema": {"name": "out", "schema": {"type": "object"}}}
    for bad in (
        {"messages": [{"role": "assistant", "content": None, "tool_calls": [{"id": "c", "function": {"name": "q", "arguments": {}}}]}]},
        {"messages": [{"role": "user", "content": "x", "tool_calls": [call]}]},
        {"messages": [{"role": "user", "content": "x", "name": "n" * 201}]},
        {"response_format": {"type": "json_schema", "json_schema": {"name": "out"}}},
        {"tools": [{"type": "function", "function": {"name": "q", "strict": "yes"}}]},
    ):  # fmt: skip
        with pytest.raises(ChatRefused):
            chat_body(ASK | bad, model="m", max_tokens=100)


def test_a_turn_is_rebuilt_from_text_and_tool_calls_only() -> None:
    call = {"id": "call_1", "type": "function", "function": {"name": "queue", "arguments": '{"a":1}'}, "index": 0}
    data = {
        "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call], "reasoning": "hidden"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 40},
    }  # fmt: skip
    message, finish, tokens_in, tokens_out = read_chat(data)  # type: ignore[misc]
    assert message == {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "queue", "arguments": '{"a":1}'}}],
    }  # fmt: skip
    assert (finish, tokens_in, tokens_out) == ("tool_calls", 1200, 40)
    # Arguments given as an object, and a call without an id, are put into the form every caller expects.
    loose = {"choices": [{"message": {"tool_calls": [{"function": {"name": "queue", "arguments": {"a": 1}}}]}}]}
    message, finish, *_ = read_chat(loose)  # type: ignore[misc]
    assert message["tool_calls"][0]["function"]["arguments"] == '{"a":1}' and message["tool_calls"][0]["id"].startswith("call_")
    text = {"choices": [{"message": {"content": [{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}]}, "finish_reason": "length"}]}
    assert read_chat(text) == ({"role": "assistant", "content": "hello"}, "length", 0, 0)
    for empty in ({}, {"choices": []}, {"choices": [{"message": {"content": "  "}}]}, {"choices": [{"message": "x"}]},
                  {"choices": [{"message": {"content": None, "tool_calls": [{"function": {"name": ""}}]}}]}):  # fmt: skip
        assert read_chat(empty) is None


def test_the_price_of_a_turn_is_its_cost_and_the_margin_rounded_up() -> None:
    terms = ChatTerms(margin_bps=2_000)
    assert terms.price(450_000) == 540 and terms.price(1) == 1 and terms.price(0) == 1
    assert terms.price(450_001) == 541
    for max_price in (1, 7, 540, 541, 99_999):
        most = terms.most_cost_nano(max_price)
        assert terms.price(most) <= max_price < terms.price(most + 1_000)
    for bad in ({"max_tokens": 0}, {"margin_bps": -1}, {"max_tokens": 70_000}):
        with pytest.raises(ValueError):
            ChatTerms(**bad)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ChatTerms(tools=1)  # type: ignore[arg-type]
    assert ChatTerms.from_json(ChatTerms(False, 512, 0).to_json()) == ChatTerms(False, 512, 0)


def test_a_provider_sells_a_turn_at_cost_plus_margin_and_says_so_in_its_info() -> None:
    node = chat_node({"what is next?": ("Ship it.", 450_000)})
    reply = node.chat(ASK, max_price=1_000)
    assert reply.message == {"role": "assistant", "content": "Ship it."} and reply.finish_reason == "stop"
    assert (reply.price, reply.cost_nano) == (540, 450_000) and node.spent_nano == 450_000
    info = ProviderInfo.from_json(node.info().to_json())
    assert info.chat == ChatTerms() and info.address == ADDRESS["a"]
    assert ProviderInfo.from_json(chat_node({}, None).info().to_json()).chat is None


def test_a_turn_over_the_maximum_is_refused_before_the_model_is_paid() -> None:
    node = chat_node({"what is next?": ("Ship it.", 450_000)})
    with pytest.raises(ProviderError) as refused:
        node.chat(ASK, max_price=539)
    assert refused.value.code == "price_above_max" and refused.value.status == 409 and node.spent_nano == 0
    with pytest.raises(ProviderError) as zero:
        node.chat(ASK, max_price=0)
    assert zero.value.code == "price_above_max"


def test_a_provider_refuses_what_it_does_not_offer() -> None:
    with pytest.raises(ProviderError) as absent:
        chat_node({}, None).chat(ASK, 1_000)
    assert absent.value.code == "chat_not_offered" and absent.value.status == 404
    plain = chat_node({"what is next?": ("Ship it.", 1_000)}, ChatTerms(tools=False))
    with pytest.raises(ProviderError) as tools:
        plain.chat(ASK | {"tools": [TOOL]}, 1_000)
    assert tools.value.code == "tools_not_offered" and plain.spent_nano == 0
    assert plain.chat(ASK | {"tools": []}, 1_000).price == 2
    with pytest.raises(ProviderError) as bad:
        plain.chat({"messages": []}, 1_000)
    assert bad.value.code == "bad_request"
    with pytest.raises(ProviderError) as nothing:
        plain.chat({"messages": [{"role": "user", "content": "unknown"}]}, 1_000)
    assert nothing.value.code == "no_turn" and nothing.value.status == 502
    with pytest.raises(ValueError, match="cannot produce chat turns"):
        ProviderNode(
            signer=KEYS["a"], domain=Market({}).domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",),
            family="a", access=object(), bid=StandingBid(200, 1), allow_unfunded_jobs=True, chat=ChatTerms(),  # type: ignore[arg-type]
        )  # fmt: skip


class FailingAccess:
    """Fails every turn the way it is told to."""

    def __init__(self, failure: Exception) -> None:
        self.failure = failure
        self.seconds: list[float | None] = []

    def chat(self, request: Any, max_tokens: int, most_cost_nano: int, seconds: float | None = None) -> ChatResult:
        self.seconds.append(seconds)
        raise self.failure


def test_a_turn_that_was_paid_for_and_came_to_nothing_is_told_apart_and_so_is_one_that_came_too_late() -> None:
    paid = FailingAccess(ModelFailure("upstream returned no turn", 450_000))
    node = chat_node({}, chat_access=paid)
    with pytest.raises(ProviderError) as gone:
        node.chat(ASK, 1_000, 12.5)
    assert gone.value.code == "paid_no_turn" and gone.value.status == 502 and node.spent_nano == 450_000
    assert paid.seconds == [12.5]  # the time left goes to the access, which pays nothing once it is too short
    late = chat_node({}, chat_access=FailingAccess(TurnTooLate("too little time is left for this turn")))
    with pytest.raises(ProviderError) as missed:
        late.chat(ASK, 1_000, 1.0)
    assert missed.value.code == "too_late" and missed.value.status == 504 and late.spent_nano == 0
    busy = chat_node({}, chat_access=FailingAccess(TurnBusy("this provider is busy with another turn")))
    with pytest.raises(ProviderError) as taken:
        busy.chat(ASK, 1_000, 10.0)
    assert taken.value.code == "busy" and taken.value.status == 503 and busy.spent_nano == 0
    # Without a chat access of its own, chat is bought through the answers' access.
    plain = chat_node({"what is next?": ("Ship it.", 1_000)})
    assert plain.chat_access is plain.access and chat_node({}, None).chat_access is None


def test_chat_turns_are_rate_limited() -> None:
    from vw_client.provider_server import Limits

    node = chat_node({"what is next?": ("Ship it.", 1_000)}, limits=Limits(chats_per_minute=2))
    node.chat(ASK, 10)
    node.chat(ASK, 10)
    with pytest.raises(ProviderError) as limited:
        node.chat(ASK, 10)
    assert limited.value.code == "rate_limited" and limited.value.status == 429


def test_the_http_server_serves_chat_to_the_token_holder_and_takes_a_long_conversation() -> None:
    node = chat_node({"what is next?": ("Ship it.", 450_000)})
    http = TestClient(create_provider_app(node))
    client = ProviderClient("http://provider", http, token=node.access_token)
    long = {"messages": [{"role": "system", "content": "x" * 600_000}, *ASK["messages"]]}
    reply = client.chat(long, 1_000)
    assert reply.message["content"] == "Ship it." and reply.price == 540 and reply.tokens_out == 2
    with pytest.raises(ProtocolError) as refused:
        client.chat(ASK, 100)
    assert refused.value.code == "price_above_max" and refused.value.status == 409
    assert http.post("/v1/chat", json={"request": ASK, "max_price": "1000"}).status_code == 401
    bearer = {"Authorization": f"Bearer {node.access_token}"}
    assert http.post("/v1/chat", json={"request": ASK}, headers=bearer).json()["error"]["code"] == "bad_request"
    assert http.post("/v1/chat", json={"request": [], "max_price": 5}, headers=bearer).json()["error"]["code"] == "bad_request"
    for seconds in (0, -1, "soon", True):
        late = http.post("/v1/chat", json={"request": ASK, "max_price": 1000, "seconds": seconds}, headers=bearer)
        assert late.json()["error"]["code"] == "bad_request"
    assert http.post("/v1/chat", json={"request": ASK, "max_price": 1000, "seconds": 20.5}, headers=bearer).status_code == 200
    assert http.post("/v1/chat", content=b"x" * (5 * 1024 * 1024), headers=bearer).status_code == 413


class ChatService(FakeService):
    def __init__(self, message: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.message = message
        self.seen: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(json.loads(request.content))
        response = super().__call__(request)
        if response.status_code != 200:
            return response
        body = {"choices": [{"message": self.message, "finish_reason": "stop"}], "usage": {"prompt_tokens": 900, "completion_tokens": 30}}
        return httpx.Response(200, headers={"payment-receipt": response.headers["payment-receipt"]}, json=body)


def test_mpp_chat_pays_once_and_sends_the_conversation_without_the_answer_instructions() -> None:
    call = {"id": "c1", "type": "function", "function": {"name": "queue", "arguments": "{}"}}
    service = ChatService({"role": "assistant", "content": "", "tool_calls": [call]}, amount=450)
    access = access_for(service, CHAT_LIMITS, extra=(("provider", {"sort": "price"}),))
    try:
        result = access.chat(ASK | {"tools": [TOOL]}, 700, most_cost_nano=450_000)
        assert result.message["tool_calls"] == [call] and result.finish_reason == "tool_calls"
        assert (result.tokens_in, result.tokens_out, result.cost_nano) == (900, 30, 450_000)
        assert dict(result.upstream)["amount"] == "450" and access.ledger.spent_today == 450
        assert access.ledger.chat_spent_today == 450
        assert len(service.paid) == 1 and len(service.seen) == 2 and service.seen[0] == service.seen[1]
        assert service.seen[0] == {
            "provider": {"sort": "price"}, "model": "openai/gpt-oss-120b", "max_tokens": 700,
            "messages": ASK["messages"], "tools": [TOOL],
        }  # fmt: skip
        # The answer path is what it was.
        service.message = {"content": "2 and 2.\nANSWER: 4"}
        assert access.answer("2+2", "arith").text == "4"
        assert service.seen[-1]["messages"][0]["role"] == "system" and service.seen[-1]["max_tokens"] == 1024
        assert access.ledger.spent_today == 900 and access.ledger.chat_spent_today == 450
    finally:
        access.close()


def test_chat_has_its_own_ceiling_and_leaves_what_jobs_are_paid_from() -> None:
    service = ChatService({"content": "hello"}, amount=450)
    access = access_for(service, CHAT_LIMITS)
    try:
        access.chat(ASK, 700, most_cost_nano=10**9)
        access.chat(ASK, 700, most_cost_nano=10**9)
        with pytest.raises(ModelFailure, match="chat spend over its cap 900") as stopped:
            access.chat(ASK, 700, most_cost_nano=10**9)
        assert stopped.value.cost_nano == 0 and len(service.paid) == 2
        service.message = {"content": "ANSWER: 4"}
        assert access.answer("2+2", "arith").text == "4"  # a job is still paid: the chat ceiling is not the daily cap
        assert access.ledger.spent_today == 1_350 and access.ledger.chat_spent_today == 900
    finally:
        access.close()
    # With no chat ceiling no chat turn is paid for.
    none = access_for(ChatService({"content": "hello"}), LIMITS)
    try:
        with pytest.raises(ModelFailure, match="chat spend over its cap 0"):
            none.chat(ASK, 700, most_cost_nano=10**9)
        assert none.ledger.spent_today == 0
    finally:
        none.close()
    for broken in ({"chat_daily_cap": -1}, {"chat_daily_cap": 2_001}, {"chat_daily_cap": True}):
        with pytest.raises(ValueError, match="refusing to start"):
            SpendLimits(**{"daily_cap": 2_000, "per_call_max": 500, "session_deposit_cap": 1_000, **broken})


def test_a_chat_turn_never_opens_the_breaker_jobs_go_by() -> None:
    service = ChatService({"content": "   "}, amount=10)
    limits = SpendLimits(daily_cap=2_000, per_call_max=500, session_deposit_cap=1_000, chat_daily_cap=1_000)
    access = access_for(service, limits)
    try:
        # Paid turns with nothing in them, and errors the request may have caused: no breaker counts them.
        for _ in range(5):
            with pytest.raises(ModelFailure, match="no turn"):
                access.chat(ASK, 700, most_cost_nano=10**9)
        service.status = 400
        for _ in range(5):
            with pytest.raises(ModelFailure, match="answered 400 after payment"):
                access.chat(ASK, 700, most_cost_nano=10**9)
        assert access.ledger.consecutive_refusals("openrouter") == 0 == access.ledger.consecutive_refusals("openrouter#chat")
        # The service's own errors open the chat breaker, and only that one.
        service.status = 503
        for _ in range(3):
            with pytest.raises(ModelFailure, match="answered 503 after payment"):
                access.chat(ASK, 700, most_cost_nano=10**9)
        assert access.ledger.consecutive_refusals("openrouter#chat") == 3
        paid = len(service.paid)
        with pytest.raises(ModelFailure, match="upstream not paid: openrouter#chat took 3 payments"):
            access.chat(ASK, 700, most_cost_nano=10**9)
        assert len(service.paid) == paid and access.unavailable() is None
        service.status, service.message = 200, {"content": "ANSWER: 4"}
        assert access.answer("2+2", "arith").text == "4"
    finally:
        access.close()


def test_a_turn_does_not_queue_behind_another_and_a_provider_that_cannot_buy_chat_stops_offering_it() -> None:
    import threading

    service = ChatService({"content": "hello"}, amount=450)
    service.hold = threading.Event()  # the paid request waits here
    access = access_for(service, SpendLimits(daily_cap=5_000, per_call_max=500, session_deposit_cap=1_000, chat_daily_cap=1_000))
    try:
        first = threading.Thread(target=lambda: access.chat(ASK, 700, most_cost_nano=10**9, seconds=20))
        first.start()
        while service.credentials == 0:
            threading.Event().wait(0.01)
        with pytest.raises(TurnBusy):
            access.chat(ASK, 700, most_cost_nano=10**9, seconds=0.2)
        service.hold.set()
        first.join(10)
        assert len(service.paid) == 1 and access.chat_unavailable() is None
        service.hold = None
        access.chat(ASK, 700, most_cost_nano=10**9)
        assert access.chat_unavailable() == "today's chat spend is within one call of its cap"
        assert access.unavailable() is None  # jobs go on
    finally:
        access.close()
    market = Market({})
    node = ProviderNode(
        signer=KEYS["a"], domain=market.domain, token=TOKEN, task_classes=("arith",), roles=("low_cost",), family="a",
        access=RecordedAccess({}), bid=StandingBid(200, 1), allow_unfunded_jobs=True, chat=ChatTerms(), chat_access=access,
    )  # fmt: skip
    assert node.info().chat is None and node.chat_unavailable() is not None


def test_a_chat_turn_is_not_paid_for_once_its_time_has_run_out() -> None:
    service = ChatService({"content": "hello"}, amount=450)
    access = access_for(service, CHAT_LIMITS)
    try:
        with pytest.raises(TurnTooLate):
            access.chat(ASK, 700, most_cost_nano=10**9, seconds=1.9)
        assert service.requests == 0 and access.ledger.spent_today == 0
        assert access.chat(ASK, 700, most_cost_nano=10**9, seconds=20).message["content"] == "hello"
    finally:
        access.close()


def test_mpp_chat_pays_nothing_for_a_turn_over_the_limit_and_the_breaker_stays_shut() -> None:
    service = ChatService({"content": "hello"}, amount=450)
    access = access_for(service, CHAT_LIMITS)
    try:
        for _ in range(4):
            with pytest.raises(TurnOverLimit, match="asks 450"):
                access.chat(ASK, 700, most_cost_nano=449_999)
        assert not service.paid and access.ledger.spent_today == 0 and access.unavailable() is None
        assert access.chat(ASK, 700, most_cost_nano=450_000).message["content"] == "hello"
        # The provider's own per-call maximum still holds, and is not the caller's limit.
        service.amount = 501
        with pytest.raises(ModelFailure, match="per-call maximum") as failure:
            access.chat(ASK, 700, most_cost_nano=10**12)
        assert not isinstance(failure.value, TurnOverLimit)
    finally:
        access.close()


def test_mpp_chat_counts_a_paid_turn_with_nothing_in_it() -> None:
    service = ChatService({"content": "   "}, amount=450)
    access = access_for(service, CHAT_LIMITS)
    try:
        with pytest.raises(ModelFailure, match="no turn") as failure:
            access.chat(ASK, 700, most_cost_nano=10**9)
        assert failure.value.cost_nano == 450_000 and access.ledger.chat_spent_today == 450
    finally:
        access.close()
    other = access_for(ChatService({"content": "x"}), CHAT_LIMITS, shape="anthropic")
    try:
        with pytest.raises(ModelFailure, match="openai shape"):
            other.chat(ASK, 10, most_cost_nano=10**9)
    finally:
        other.close()


def test_openai_compatible_access_holds_a_turn_to_the_most_it_can_cost() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1_000, "completion_tokens": 100},
        })  # fmt: skip

    access = OpenAICompatibleAccess(
        base_url="https://model.example/v1", api_key="k", model="m", in_nano_per_mtok=1_000_000_000,
        out_nano_per_mtok=2_000_000_000, http=httpx.Client(transport=httpx.MockTransport(handler)),
    )  # fmt: skip
    # Every byte of what is sent counts as an input token: the tools too, which can be longer than the messages.
    asked = ASK | {"tools": [TOOL]}
    size = len(json.dumps(chat_body(asked, model="m", max_tokens=50), separators=(",", ":")).encode())
    assert size > len(json.dumps(ASK["messages"])) + len(json.dumps(TOOL)) - 10
    worst = size * 1_000 + 50 * 2_000
    with pytest.raises(TurnOverLimit):
        access.chat(asked, 50, most_cost_nano=worst - 1)
    with pytest.raises(TurnTooLate):
        access.chat(asked, 50, most_cost_nano=worst, seconds=1.0)
    assert not sent
    result = access.chat(asked, 50, most_cost_nano=worst)
    assert result.cost_nano == 1_000 * 1_000 + 100 * 2_000 and sent[0]["model"] == "m" and sent[0]["max_tokens"] == 50
    assert "system" not in json.dumps(sent[0]["messages"][1])


def test_a_lineup_entry_serves_chat_only_when_it_says_so() -> None:
    from vw_client.mpp_directory import Directory

    common = {
        "chain_id": 4217, "settlement": "0x" + "11" * 20, "token": OUSD_LIKE, "task_classes": ["default"],
        "payer_key_env": "VW_PAYER_KEY", "currencies": [OUSD_LIKE], "chat": {"tools": True, "max_tokens": 4096, "margin_bps": 2000},
        "limits": {"daily_cap": 2_000_000, "per_call_max": 20_000, "session_deposit_cap": 1_000_000, "chat_daily_cap": 500_000},
    }  # fmt: skip
    entry = {"name": "a", "service": "openrouter", "model": "openai/gpt-oss-120b", "family": "openai", "roles": ["low_cost"],
             "max_tokens": 1024, "port": 9101, "kms_key": "alias/a"}  # fmt: skip
    directory = Directory.load(None)
    quiet = lambda _: None
    assert "chat" not in provider_config(common, entry, directory, quiet)
    assert provider_config(common, entry | {"chat": True}, directory, quiet)["chat"] == common["chat"]
    own = {"tools": False, "max_tokens": 512, "margin_bps": 0}
    assert provider_config(common, entry | {"chat": own}, directory, quiet)["chat"] == own
    assert ChatTerms(**provider_config(common, entry | {"chat": own}, directory, quiet)["chat"]) == ChatTerms(False, 512, 0)
    from vw_client.provider_cli import ConfigError

    no_ceiling = common | {"limits": {"daily_cap": 2_000_000, "per_call_max": 20_000, "session_deposit_cap": 1_000_000}}
    with pytest.raises(ConfigError, match="chat_daily_cap"):
        provider_config(no_ceiling, entry | {"chat": True}, directory, quiet)
    with pytest.raises(ConfigError, match="openai shape"):
        provider_config(common, entry | {"chat": True, "service": "anthropic", "model": "claude-haiku-5-5", "shape": "anthropic"}, directory, quiet)


OUSD_LIKE = "0x20c0000000000000000000006a37da5c996874be"


def test_a_wrapped_provider_buys_chat_through_its_own_charge_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    from vw_client.mpp_access import MppAccess
    from vw_client.provider_cli import build_node

    env = {"VW_PAYER_KEY": "0x" + "11" * 32, "PROVIDER_KEY": "0x" + "22" * 32}
    monkeypatch.setenv("VW_PAYER_KEY", env["VW_PAYER_KEY"])  # pympp reads it itself
    config = {
        "key_env": "PROVIDER_KEY", "settlement": "0x" + "11" * 20, "chain_id": 4217, "token": OUSD_LIKE,
        "task_classes": ["default"], "roles": ["low_cost"], "family": "openai", "allow_unfunded_jobs": True,
        "chat": {"tools": True, "max_tokens": 4096, "margin_bps": 2000},
        "access": {
            "kind": "mpp", "service": "openrouter", "model": "openai/gpt-oss-120b", "intent": "session",
            "payer_key_env": "VW_PAYER_KEY", "currencies": [OUSD_LIKE],
            "limits": {"daily_cap": 2_000_000, "per_call_max": 20_000, "session_deposit_cap": 1_000_000, "chat_daily_cap": 500_000},
        },
    }  # fmt: skip
    node = build_node(config, env)
    try:
        answers, chat = node.access, node.chat_access
        assert isinstance(answers, MppAccess) and isinstance(chat, MppAccess) and chat is not answers
        # A long turn holds neither the answers' connection nor a session channel; the money is one ledger's.
        assert (answers.service.intent, chat.service.intent) == ("session", "charge")
        assert chat.channels is None and chat.ledger is answers.ledger and chat.ledger.limits.chat_daily_cap == 500_000
        assert node.info().chat == ChatTerms()
    finally:
        node.access.close()  # type: ignore[attr-defined]
        node.chat_access.close()  # type: ignore[union-attr]
    plain = build_node({key: value for key, value in config.items() if key != "chat"}, env)
    try:
        assert plain.chat_access is None and plain.info().chat is None
    finally:
        plain.access.close()  # type: ignore[attr-defined]
