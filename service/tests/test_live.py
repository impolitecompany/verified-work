"""Live mode: configuration refusals, and LiveProviders against a mocked transport. No network."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import MakeService

from vw_service.config import ConfigError, LiveSettings, Settings
from vw_service.providers import LiveProviders, SpendCapExceeded, Task

ENV = {
    "VW_MODE": "live",
    "VW_LIVE_BASE_URL": "https://models.invalid/v1",
    "VW_LIVE_API_KEY": "sk-test-not-a-real-key",
    "VW_LIVE_LOW_COST_MODELS": "small-a, small-b",
    "VW_LIVE_TRUSTED_MODEL": "big",
    "VW_LIVE_LOW_COST_USD_PER_MTOK_IN": "0.10",
    "VW_LIVE_LOW_COST_USD_PER_MTOK_OUT": "0.40",
    "VW_LIVE_TRUSTED_USD_PER_MTOK_IN": "3",
    "VW_LIVE_TRUSTED_USD_PER_MTOK_OUT": "15",
    "VW_LIVE_DAILY_SPEND_CAP_USD": "2.50",
}


class Meter:
    def __init__(self, spent: int = 0) -> None:
        self.spent = spent

    def spent_today(self) -> int:
        return self.spent

    def add(self, nano: int) -> None:
        self.spent += nano


class Upstream:
    """Scripted OpenAI-compatible endpoint. Records every request it receives."""

    def __init__(self, replies: dict[str, str] | None = None, usage: bool = True, status: int = 200) -> None:
        self.replies = replies or {}
        self.usage = usage
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "upstream down"})
        model = json.loads(request.content)["model"]
        body: dict[str, object] = {"choices": [{"message": {"content": self.replies.get(model, "")}}]}
        if self.usage:
            body["usage"] = {"prompt_tokens": 1000, "completion_tokens": 500}
        return httpx.Response(200, json=body)


def live_settings(**overrides: object) -> LiveSettings:
    settings = Settings.from_env(ENV).live
    assert settings is not None
    return LiveSettings(**{**settings.__dict__, **overrides})  # type: ignore[arg-type]


def test_default_mode_is_recorded_and_live_must_be_asked_for() -> None:
    assert Settings.from_env({}).mode == "recorded" and Settings.from_env({}).live is None
    # Live variables alone do not switch the mode.
    assert Settings.from_env({k: v for k, v in ENV.items() if k != "VW_MODE"}).mode == "recorded"
    with pytest.raises(ConfigError):
        Settings.from_env({"VW_MODE": "production"})


def test_live_mode_refuses_to_start_without_a_daily_spend_cap() -> None:
    without_cap = {k: v for k, v in ENV.items() if k != "VW_LIVE_DAILY_SPEND_CAP_USD"}
    with pytest.raises(ConfigError, match="VW_LIVE_DAILY_SPEND_CAP_USD is not set"):
        Settings.from_env(without_cap)
    with pytest.raises(ConfigError, match="must be above zero"):
        Settings.from_env({**ENV, "VW_LIVE_DAILY_SPEND_CAP_USD": "0"})
    with pytest.raises(ConfigError, match="VW_LIVE_API_KEY"):
        Settings.from_env({k: v for k, v in ENV.items() if k != "VW_LIVE_API_KEY"})
    with pytest.raises(ConfigError, match="live mode needs"):
        Settings(mode="live")  # no way to construct live settings without the cap either
    settings = Settings.from_env(ENV)
    assert settings.mode == "live" and settings.live is not None
    assert settings.live.daily_spend_cap_nano == 2_500_000_000 and settings.live.request_spend_cap_nano == 50_000_000
    assert settings.live.low_cost_models == ("small-a", "small-b")
    assert "sk-test" not in repr(settings)  # the upstream key stays out of reprs and so out of logs


def test_live_call_parses_the_answer_and_books_the_real_cost() -> None:
    upstream = Upstream({"small-a": "17 + 25 = 42\nANSWER: **42**", "big": "no final line"})
    meter = Meter()
    providers = LiveProviders(live_settings(), meter, transport=httpx.MockTransport(upstream))
    task = providers.prepare("What is 17 + 25?")
    answer = providers.answer("small-a", task)
    assert answer.text == "**42**"  # extraction only; canonicalisation happens in the job
    # 1000 prompt tokens at 0.10 USD/Mtok + 500 completion tokens at 0.40 USD/Mtok = 0.0003 USD.
    assert answer.cost_nano == 300_000 and meter.spent == 300_000 and task.spent_nano == 300_000
    request = upstream.requests[0]
    assert str(request.url) == "https://models.invalid/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test-not-a-real-key"
    sent = json.loads(request.content)
    assert sent["model"] == "small-a" and sent["max_tokens"] == 1024
    assert sent["messages"][-1] == {"role": "user", "content": "What is 17 + 25?"}
    # The trusted model is priced at its own rate; an output without the ANSWER line is no answer.
    trusted = providers.answer("big", task)
    assert trusted.text == "" and trusted.cost_nano == 1000 * 3_000 + 500 * 15_000 == 10_500_000
    assert meter.spent == 10_800_000
    with pytest.raises(ValueError):
        providers.answer("some-other-model", task)
    assert len(upstream.requests) == 2


def test_live_caps_are_enforced_before_the_call() -> None:
    upstream = Upstream({"small-a": "ANSWER: 1"})
    transport = httpx.MockTransport(upstream)
    prompt = "x" * 100
    probe = LiveProviders(live_settings(), Meter(), transport=transport)
    worst = probe.worst_case_nano("small-a", prompt)
    assert worst >= (100 * 100_000 + 1024 * 400_000) // 1_000_000  # at least the prompt and the full output allowance

    # Daily cap: refused when the worst case would pass it, allowed when it just fits.
    meter = Meter(spent=1_000_000)
    daily = LiveProviders(live_settings(daily_spend_cap_nano=1_000_000 + worst - 1), meter, transport=transport)
    with pytest.raises(SpendCapExceeded) as refused:
        daily.answer("small-a", daily.prepare(prompt))
    assert refused.value.scope == "daily" and upstream.requests == [] and meter.spent == 1_000_000
    fits = LiveProviders(live_settings(daily_spend_cap_nano=1_000_000 + worst), meter, transport=transport)
    assert fits.answer("small-a", fits.prepare(prompt)).text == "1" and len(upstream.requests) == 1

    # Per-request cap: counts what this request already spent.
    per_request = LiveProviders(live_settings(request_spend_cap_nano=worst), Meter(), transport=transport)
    task = Task(prompt=prompt)
    per_request.answer("small-a", task)
    assert len(upstream.requests) == 2
    with pytest.raises(SpendCapExceeded) as second:
        per_request.answer("small-b", task)
    assert second.value.scope == "request" and len(upstream.requests) == 2


def test_live_books_the_worst_case_when_the_real_cost_is_unknown() -> None:
    prompt = "What is 1 + 1?"
    silent = Upstream({"small-a": "ANSWER: 2"}, usage=False)
    meter = Meter()
    providers = LiveProviders(live_settings(), meter, transport=httpx.MockTransport(silent))
    worst = providers.worst_case_nano("small-a", prompt)
    assert providers.answer("small-a", providers.prepare(prompt)).cost_nano == worst and meter.spent == worst

    failing = Upstream(status=500)
    meter = Meter()
    providers = LiveProviders(live_settings(), meter, transport=httpx.MockTransport(failing))
    with pytest.raises(httpx.HTTPStatusError):
        providers.answer("small-a", providers.prepare(prompt))
    assert meter.spent == worst and len(failing.requests) == 1  # one attempt, no retry, booked as spent


def test_live_base_url_must_be_https() -> None:
    with pytest.raises(ValueError, match="https"):
        LiveProviders(live_settings(base_url="http://models.invalid/v1"), Meter())
    LiveProviders(live_settings(base_url="http://127.0.0.1:9/v1"), Meter()).close()  # loopback is allowed; no call made


def test_live_providers_through_the_api(make_service: MakeService) -> None:
    upstream = Upstream({"small-a": "ANSWER: 4", "small-b": "ANSWER: 5", "big": "ANSWER: 5"})
    settings = Settings.from_env(ENV)
    assert settings.live is not None
    meter = Meter()
    providers = LiveProviders(settings.live, meter, transport=httpx.MockTransport(upstream))
    service = make_service(providers, mode="live", live=settings.live)
    _, _, auth = service.new_key(1_000_000)
    body = service.client.post("/v1/answers", json={"prompt": "What is 2 + 3?"}, headers=auth).json()
    assert body["status"] == "resolved" and body["answer"] == "5" and body["charged"] == 111_100
    assert body["model_cost_usd"] == pytest.approx((2 * 300_000 + 10_500_000) / 1e9)
    assert body["baseline"]["trusted_model_cost_usd"] is None  # not known without calling the trusted model
    assert meter.spent == 2 * 300_000 + 10_500_000 and len(upstream.requests) == 3
    assert service.client.get("/v1/examples").json() == {"mode": "live", "total": 0, "examples": []}

    # Once the daily cap is reached no call goes out, the job has no answer, and nothing is charged.
    meter.spent = settings.live.daily_spend_cap_nano
    balance = service.store.balance(1)
    refused = service.client.post("/v1/answers", json={"prompt": "What is 2 + 3?"}, headers=auth)
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "upstream_budget_exhausted"
    assert len(upstream.requests) == 3 and service.store.balance(1) == balance
