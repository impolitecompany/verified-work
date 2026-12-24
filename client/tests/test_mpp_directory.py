"""The directory loader, unpaid quotes and the provider config. Nothing here reaches the network: HTTP
goes to an httpx mock transport, and no test holds a payment method."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from vw_client import mpp_directory as directory
from vw_client.mpp_directory import Directory, DirectoryError, parse_challenges, quote, quoted_amount, recorded_quotes
from vw_client.provider_cli import ConfigError, build_access, build_node, main

OUSD = "0x20c0000000000000000000006a37da5c996874be"
KEY = "0x" + "11" * 32  # a throwaway test key, never funded


def test_cached_listing_has_the_model_services_and_no_posted_model_price() -> None:
    listing = Directory.load()
    assert listing.fetched == "2026-12-15" and listing.source == directory.DIRECTORY_URL
    openrouter = listing.get("openrouter")
    assert openrouter.url == "https://openrouter.mpp.tempo.xyz" and set(openrouter.intents) == {"charge", "session"}
    assert OUSD in openrouter.assets
    chat = openrouter.endpoint("chat")
    assert chat is not None and chat.path == "/v1/chat/completions" and chat.amount is None  # the price is dynamic
    assert listing.get("anthropic").endpoint("messages") is not None
    assert {"deepseek", "mistral", "groq", "openai"} <= set(listing.services)
    with pytest.raises(DirectoryError):
        listing.get("nope")


def test_refresh_keeps_only_model_services_and_writes_the_cache(tmp_path: Path) -> None:
    full = {
        "version": 1,
        "services": [
            {"id": "m", "name": "M", "serviceUrl": "https://m.example", "categories": ["ai"],
             "methods": {"tempo": {"intents": ["charge"], "assets": [OUSD.upper().replace("0X", "0x")]}},
             "endpoints": [{"method": "POST", "path": "/v1/chat/completions", "payment": {"intent": "charge", "amount": "700"}},
                           {"method": "POST", "path": "/v1/images", "payment": {"intent": "charge"}}]},
            {"id": "weather", "name": "W", "serviceUrl": "https://w.example", "categories": ["data"], "endpoints": []},
            {"id": "plain", "name": "P", "serviceUrl": "http://p.example", "categories": ["ai"],
             "endpoints": [{"method": "POST", "path": "/chat"}]},
        ],
    }  # fmt: skip
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        return httpx.Response(200, json=full)

    out = tmp_path / "listing.json"
    fresh = Directory.refresh(httpx.Client(transport=httpx.MockTransport(handler)), out=out, today="2027-01-02")
    assert seen == [("GET", directory.DIRECTORY_URL)]
    assert list(fresh.services) == ["m"] and fresh.get("m").endpoints[0].amount == 700 and len(fresh.get("m").endpoints) == 1
    again = Directory.load(out)
    assert again.fetched == "2027-01-02" and again.get("m").assets == (OUSD,)
    bad = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"nope": 1})))
    with pytest.raises(DirectoryError):
        Directory.refresh(bad)


def challenge(amount: str, intent: str = "charge") -> str:
    request = base64.urlsafe_b64encode(json.dumps({"amount": amount, "currency": OUSD, "recipient": "0xabc"}).encode())
    return f'Payment id="x", realm="r", method="tempo", intent="{intent}", request="{request.decode().rstrip("=")}"'


def test_a_quote_is_one_unpaid_request_and_reads_the_challenge() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = [("WWW-Authenticate", challenge("450")), ("WWW-Authenticate", challenge("450", "session"))]
        return httpx.Response(402, headers=headers, json={"error": "payment required"})

    offers = quote("https://m.example/v1/chat/completions", {"model": "x"}, httpx.Client(transport=httpx.MockTransport(handler)))
    assert [(o["intent"], o["request"]["amount"]) for o in offers] == [("charge", "450"), ("session", "450")]
    assert len(requests) == 1 and "authorization" not in requests[0].headers  # no credential: nothing can be paid
    served = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    assert quote("https://m.example/x", {}, served) == []
    assert parse_challenges(['Bearer realm="x"', 'Payment id="1", request="!!!"']) == []


def test_recorded_quotes_and_the_table_label_their_sources() -> None:
    quotes = recorded_quotes()
    assert all(q.amount > 0 and q.intent in ("charge", "session") for q in quotes)
    assert quoted_amount("openrouter", "google/gemma-3-27b-it", 1024) == 240
    assert quoted_amount("openrouter", "anthropic/claude-sonnet-5.5", 1024) == 14370  # the largest of the readings
    assert quoted_amount("openrouter", "no/such-model", 1024) is None
    table = directory.table()
    assert "(challenge)" in table and "(computed)" in table
    assert "| google/gemma-3-27b-it | openrouter | charge | 1024 | 0.000240 |" in table
    assert directory.list_price_usd("openai/gpt-oss-120b", 60, 3000) == pytest.approx(0.0010854)
    assert set(directory.MODEL_IDS.values()) == set(directory.LIST_PRICES)


# ---- provider config --------------------------------------------------------------------------------

BASE: dict[str, Any] = {
    "key_env": "VW_PROVIDER_KEY", "chain_id": 42431, "settlement": "0x" + "5e" * 20, "token": OUSD,
    "task_classes": ["arith"], "roles": ["low_cost"], "family": "openai", "allow_unfunded_jobs": True,
}  # fmt: skip
MPP: dict[str, Any] = {
    "kind": "mpp", "service": "openrouter", "model": "openai/gpt-oss-120b",
    "limits": {"daily_cap": 2_000_000, "per_call_max": 20_000, "session_deposit_cap": 1_000_000},
}  # fmt: skip


def test_a_wrapped_provider_refuses_to_start_without_all_three_limits_or_without_a_wallet() -> None:
    env = {"VW_PROVIDER_KEY": KEY, "TEMPO_PRIVATE_KEY": KEY}
    for missing in ("daily_cap", "per_call_max", "session_deposit_cap"):
        limits = {k: v for k, v in MPP["limits"].items() if k != missing}
        with pytest.raises(ConfigError, match="refusing to start"):
            build_access(MPP | {"limits": limits}, env)
    with pytest.raises(ConfigError, match="refusing to start"):
        build_access({k: v for k, v in MPP.items() if k != "limits"}, env)
    with pytest.raises(ConfigError, match="TEMPO_PRIVATE_KEY"):
        build_access(MPP, {"VW_PROVIDER_KEY": KEY})
    with pytest.raises(ConfigError, match="does not list the session intent"):
        build_access(MPP | {"service": "deepseek", "intent": "session"}, env)
    with pytest.raises(ConfigError, match="VW_PROVIDER_KEY"):
        build_node(BASE | {"access": MPP}, {"TEMPO_PRIVATE_KEY": KEY})


def test_a_wrapped_provider_starts_from_the_recorded_quote_and_defaults_to_charge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPO_PRIVATE_KEY", KEY)  # pympp reads the variable itself
    env = {"VW_PROVIDER_KEY": KEY, "TEMPO_PRIVATE_KEY": KEY}
    access, start_nano, kind = build_access(MPP, env)
    try:
        assert kind == "mpp" and access.service.intent == "charge"  # type: ignore[attr-defined]
        assert access.service.url == "https://openrouter.mpp.tempo.xyz/v1/chat/completions"  # type: ignore[attr-defined]
        assert start_nano == 554 * 1_000  # the recorded 402 quote for this model at 1024 tokens
    finally:
        access.close()  # type: ignore[attr-defined]
    session, _, _ = build_access(MPP | {"intent": "session"}, env)
    try:
        assert session.service.intent == "session"  # type: ignore[attr-defined]
    finally:
        session.close()  # type: ignore[attr-defined]
    node = build_node(BASE | {"access": MPP, "bid": {"margin_bps": 1000}}, env)
    try:
        assert node.roles == ("low_cost",) and node.bid.price("arith") > 554
        assert KEY not in repr(node.signer) and KEY[2:] not in repr(node.signer)
    finally:
        node.access.close()  # type: ignore[attr-defined]


def test_without_a_recorded_quote_the_provider_reads_the_live_402_once_when_told_to(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEMPO_PRIVATE_KEY", KEY)
    env = {"VW_PROVIDER_KEY": KEY, "TEMPO_PRIVATE_KEY": KEY}
    unrecorded = MPP | {"max_tokens": 77}  # no recorded quote at 77 tokens
    assert quoted_amount("openrouter", "openai/gpt-oss-120b", 77) is None
    asked: list[Any] = []

    def fake(service: Any) -> int | None:
        asked.append(service)
        return 12_054

    for access_config, expected, calls in (
        (unrecorded, 20_000, 0),  # not told to: the per-call limit, and nothing is asked
        (unrecorded | {"quote_at_start": True}, 12_054, 1),  # told to: the live quote
        (MPP | {"quote_at_start": True}, 554, 1),  # a recorded quote wins; nothing more is asked
    ):
        access, start_nano, _ = build_access(access_config, env, quote_live=fake)
        access.close()  # type: ignore[attr-defined]
        assert (start_nano, len(asked)) == (expected * 1_000, calls)
    # A quote above the per-call limit starts at the limit; an unreadable service leaves the limit.
    for live, expected in ((99_999, 20_000), (None, 20_000)):
        access, start_nano, _ = build_access(unrecorded | {"quote_at_start": True}, env, quote_live=lambda _s, v=live: v)
        access.close()  # type: ignore[attr-defined]
        assert start_nano == expected * 1_000


def test_the_live_quote_takes_the_largest_offer_of_the_providers_intent_and_currency() -> None:
    from vw_client.mpp_access import UpstreamService
    from vw_client.provider_cli import live_quote

    def challenge(intent: str, amount: str, currency: str) -> str:
        request = base64.urlsafe_b64encode(json.dumps({"amount": amount, "currency": currency}).encode()).decode().rstrip("=")
        return f'Payment id="x", realm="r", method="tempo", intent="{intent}", request="{request}"'

    other = "0x" + "99" * 20
    headers = [
        ("www-authenticate", challenge("session", "12054", OUSD)),
        ("www-authenticate", challenge("session", "13000", other)),  # a currency the provider does not pay in
        ("www-authenticate", challenge("charge", "50000", OUSD)),  # another intent
    ]
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(402, headers=headers)

    service = UpstreamService(service="anthropic", url="https://anthropic.mpp.tempo.xyz/v1/messages", model="claude",
                              intent="session", max_tokens=1024, shape="anthropic", currencies=(OUSD,))  # fmt: skip
    http = httpx.Client(transport=httpx.MockTransport(handle))
    assert live_quote(service, http) == 12_054
    assert "authorization" not in seen[0].headers and json.loads(seen[0].content)["max_tokens"] == 1024  # unpaid
    down = httpx.Client(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down"))))
    assert live_quote(service, down) is None


def test_cli_check_reports_config_errors_without_starting(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "provider.json"
    path.write_text(json.dumps(BASE | {"access": {"kind": "openai", "base_url": "https://u.example/v1", "model": "m",
                                                  "api_key_env": "UPSTREAM_KEY", "usd_per_mtok_in": 0.1, "usd_per_mtok_out": 0.4}}))  # fmt: skip
    assert main(["check", "--config", str(path)], {"VW_PROVIDER_KEY": KEY}) == 2
    assert "UPSTREAM_KEY" in capsys.readouterr().err
    assert main(["check", "--config", str(path)], {"VW_PROVIDER_KEY": KEY, "UPSTREAM_KEY": "sk-test"}) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["provider"]["family"] == "openai" and "sk-test" not in out and KEY not in out


# ---- the CLI-built provider checks jobs against the contract ---------------------------------------------


class Rpc:
    """A scripted read-only node: answers the views the provider reads and records every method."""

    def __init__(self, chain_id: int = 42431, credit: int = 10**9, locked_until: int = 2**40) -> None:
        self.chain_id, self.credit, self.locked_until = chain_id, credit, locked_until
        self.trusted, self.fee_bps, self.nonce_used, self.methods = True, 200, False, []
        self.down = False

    def __call__(self, method: str, params: list[Any]) -> Any:
        from vw_client.settlement_backend import selector

        self.methods.append(method)
        if method == "eth_chainId":
            return hex(self.chain_id)
        if self.down:
            raise OSError("node down")
        if method == "eth_getLogs":
            return []
        assert method == "eth_call", method  # a provider never asks the node to send anything
        head = bytes.fromhex(params[0]["data"][2:10])
        values = {
            selector("feeBps()"): self.fee_bps, selector("flatFee()"): 0, selector("creditOf(address,address)"): self.credit,
            selector("lockedUntil(address,address)"): self.locked_until,
            selector("isNonceUsed(address,uint256)"): int(self.nonce_used),
            selector("isTrustedProvider(address)"): int(self.trusted),
        }  # fmt: skip
        return "0x" + values[head].to_bytes(32, "big").hex()


CHAIN_CONFIG = {k: v for k, v in BASE.items() if k != "allow_unfunded_jobs"} | {
    "access": {"kind": "openai", "base_url": "https://u.example/v1", "model": "m", "api_key_env": "UPSTREAM_KEY",
               "usd_per_mtok_in": 0.1, "usd_per_mtok_out": 0.4},
}  # fmt: skip
ENV = {"VW_PROVIDER_KEY": KEY, "UPSTREAM_KEY": "sk-test"}


def test_the_cli_refuses_to_build_a_provider_that_cannot_check_jobs() -> None:
    with pytest.raises(ConfigError, match="refusing to start: the config needs 'rpc_url_env'"):
        build_node(CHAIN_CONFIG, ENV)
    with pytest.raises(ConfigError, match="VW_PROVIDER_RPC_URL"):
        build_node(CHAIN_CONFIG | {"rpc_url_env": "VW_PROVIDER_RPC_URL"}, ENV)
    with pytest.raises(ConfigError, match="another chain"):
        build_node(CHAIN_CONFIG, ENV, rpc=Rpc(chain_id=31337))
    with pytest.raises(ConfigError, match="not allowed"):
        build_node(CHAIN_CONFIG | {"chain_id": 4217}, ENV, rpc=Rpc(chain_id=4217))  # mainnet: not from this code
    with pytest.raises(ConfigError, match="at least 32"):
        build_node(CHAIN_CONFIG | {"access_token_env": "TOKEN"}, ENV | {"TOKEN": "short"}, rpc=Rpc())
    with pytest.raises(ConfigError):
        build_node(CHAIN_CONFIG | {"limits_per_caller": {"new_jobs_per_minute": 0}}, ENV, rpc=Rpc())
    node = build_node(CHAIN_CONFIG | {"access_token_env": "TOKEN"}, ENV | {"TOKEN": "t" * 40}, rpc=Rpc())
    assert node.access_token == "t" * 40 and node._funds_check is not None


@pytest.mark.parametrize(
    ("reason", "spoil"),
    [
        ("insufficient_credit", lambda rpc: setattr(rpc, "credit", 10)),
        ("credit_not_locked", lambda rpc: setattr(rpc, "locked_until", 0)),
        ("trusted_provider_not_allowlisted", lambda rpc: setattr(rpc, "trusted", False)),
        ("fee_above_max", lambda rpc: setattr(rpc, "fee_bps", 500)),
        ("nonce_used", lambda rpc: setattr(rpc, "nonce_used", True)),
        ("contract_unreadable", lambda rpc: setattr(rpc, "down", True)),
    ],
)
def test_the_cli_built_provider_reads_the_contract_before_any_model_call(reason: str, spoil: Any) -> None:
    from vw_client.canonical import keccak256, task_class_id
    from vw_client.provider_server import ProviderError
    from vw_client.settlement import JobAuthorization, LocalSigner

    rpc = Rpc()
    node = build_node(CHAIN_CONFIG, ENV, rpc=rpc)
    calls = []

    class Upstream:
        def answer(self, prompt: str, task_class: str) -> Any:
            calls.append(prompt)
            raise AssertionError("no model call may be made for a job that is not backed")

    node.access = Upstream()
    caller = LocalSigner("0x" + "22" * 32)
    auth = JobAuthorization(
        caller.address, 1, node.token, node.address, b"\x0b" * 20, bytes(20), b"\x0c" * 20, task_class_id("arith"),
        keccak256(b"q"), 1_000, 1_000, 0, 1_000, 200, 0, 5_000, 2**33, 2**33 + 600,
    )  # fmt: skip
    signature = caller.sign_digest(node.domain.digest(auth.job_key()))
    spoil(rpc)
    with pytest.raises(ProviderError) as refused:
        node.commit(auth, signature, "q", "arith")
    assert refused.value.code == "job_not_backed" and reason in refused.value.message and calls == []
    assert set(rpc.methods) <= {"eth_chainId", "eth_call", "eth_getLogs"}


def test_an_answer_inside_a_resellers_envelope_is_read() -> None:
    from vw_client.mpp_access import UpstreamService, usage_of

    service = UpstreamService(service="groq", url="https://groq.example/chat", model="m")
    reply = {"choices": [{"message": {"content": "ANSWER: 42"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 7}}
    for data in (reply, {"success": True, "data": reply}, reply | {"data": {"other": 1}}):
        assert service.text_of(data) == "42" and "in 7" in usage_of(data)
    assert service.text_of({"success": False, "data": None}) is None
    assert "keys ['error']" in service.why_no_text({"data": {"error": "x"}})
