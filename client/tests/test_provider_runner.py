"""The provider runner (config checks, restart, shutdown, health), the lineup generator and the session
channel store. Children are small scripts that stand in for `provider_cli serve`; nothing is paid and
nothing reaches the network but 127.0.0.1."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from vw_client.mpp_access import FileChannelKv
from vw_client.mpp_directory import Directory
from vw_client.provider_cli import ConfigError, build_access
from vw_client.provider_lineup import generate, variables
from vw_client.provider_runner import Restart, RunnerConfig, Supervisor, load_runner

USDC_E = "0x20c000000000000000000000b9537d11c60e8b50"
PATH_USD = "0x20c0000000000000000000000000000000000000"
KEY = "0x" + "11" * 32  # a throwaway test key, never funded
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "provider-lineup.example.json"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def provider(name: str, port: int, **changes: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "key_env": f"KEY_{name.upper()}", "access_token_env": f"TOKEN_{name.upper()}", "chain_id": 42431,
        "listen": {"host": "127.0.0.1", "port": port}, "allow_unfunded_jobs": True,
        "access": {"kind": "recorded", "model": "openai-gpt-oss-120b"},
    }  # fmt: skip
    return {"name": name, "config": config | changes}


def runner(*providers: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"health": {"port": free_port()}, "providers": list(providers), **extra}


# ---- config checks -----------------------------------------------------------------------------------


def test_a_runner_config_is_refused_on_any_shared_or_unsafe_setting() -> None:
    good = load_runner(runner(provider("a", 9101), provider("b", 9102)))
    assert [p.name for p in good.providers] == ["a", "b"] and good.restart == Restart()
    bad = {
        "no providers": runner(),
        "same name": runner(provider("a", 9101), provider("a", 9102)),
        "same port": runner(provider("a", 9101), provider("b", 9101)),
        "public host": runner(provider("a", 9101, listen={"host": "0.0.0.0", "port": 9101})),
        "no port": runner(provider("a", 9101, listen={"host": "127.0.0.1"})),
        "health port": {"health": {"port": 9101}, "providers": [provider("a", 9101)]},
        "same key": runner(provider("a", 9101), provider("b", 9102, key_env="KEY_A")),
        "same kms key": runner(provider("a", 9101, key_env=None, kms_key="alias/x"),
                               provider("b", 9102, key_env=None, kms_key="alias/x")),
        "two keys": runner(provider("a", 9101, kms_key="alias/x")),
        "no token": runner(provider("a", 9101, access_token_env=None)),
        "same token": runner(provider("a", 9101), provider("b", 9102, access_token_env="TOKEN_A")),
        "mainnet unflagged": runner(provider("a", 9101, chain_id=4217)),
        "mainnet recorded": runner(provider("a", 9101, chain_id=4217, allow_mainnet=True)),
        "payer is signer": runner(provider("a", 9101, access={"kind": "mpp", "payer_key_env": "KEY_A"})),
        "bad name": runner(provider("A b", 9101)),
        "bad backoff": runner(provider("a", 9101), restart={"initial_seconds": 9, "max_seconds": 1}),
    }  # fmt: skip
    for case, raw in bad.items():
        with pytest.raises(ConfigError):
            load_runner(raw)
            pytest.fail(case)


def test_session_providers_get_their_own_channel_store_and_children_only_their_own_secrets(tmp_path: Path) -> None:
    session = {"kind": "mpp", "intent": "session", "payer_key_env": "PAYER"}
    loaded = load_runner(
        runner(provider("a", 9101, access=session), provider("b", 9102, access=session), state_dir=str(tmp_path))
    )
    stores = [p.config["access"]["channel_store"] for p in loaded.providers]
    assert stores == [str(tmp_path / "a" / "channels.json"), str(tmp_path / "b" / "channels.json")]
    with pytest.raises(ConfigError, match="channel store"):
        load_runner(runner(provider("a", 9101, access=session | {"channel_store": "/x"}),
                           provider("b", 9102, access=session | {"channel_store": "/x"})))  # fmt: skip
    base = {"KEY_A": "ka", "KEY_B": "kb", "TOKEN_A": "ta", "TOKEN_B": "tb", "PAYER": "p", "PATH": "/bin"}
    a, b = loaded.providers
    assert loaded.env_for(a, base) == {"KEY_A": "ka", "TOKEN_A": "ta", "PAYER": "p", "PATH": "/bin"}
    assert loaded.env_for(b, base) == {"KEY_B": "kb", "TOKEN_B": "tb", "PAYER": "p", "PATH": "/bin"}


# ---- supervision -------------------------------------------------------------------------------------

CHILD = """
import json, signal, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
config = json.load(open(sys.argv[1]))
mode = config.get("mode", "serve")
print("child up", flush=True)
if mode == "exit":
    sys.exit(3)
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(1)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"address": "0x" + "ab" * 20}).encode()
        status = 200 if self.path == "/v1/provider" else 404
        if mode == "unavailable" and status == 200:
            status = 503
            body = json.dumps({"error": {"code": "unavailable", "message": "the breaker is open"}}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
HTTPServer(("127.0.0.1", config["listen"]["port"]), Handler).serve_forever()
"""


def supervisor(tmp_path: Path, loaded: RunnerConfig) -> tuple[Supervisor, io.StringIO]:
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    out = io.StringIO()
    workdir = tmp_path / "work"
    workdir.mkdir()
    return Supervisor(loaded, workdir, env=dict(os.environ), command=lambda p: [sys.executable, str(script), str(p)], out=out), out


async def until(condition: Any, seconds: float = 15.0) -> None:
    for _ in range(int(seconds / 0.05)):
        if await condition() if asyncio.iscoroutinefunction(condition) else condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


def test_a_child_that_exits_is_restarted_with_growing_backoff_and_logged(tmp_path: Path) -> None:
    loaded = load_runner(runner(provider("good", free_port()), provider("flaky", free_port(), mode="exit"),
                                restart={"initial_seconds": 0.05, "max_seconds": 0.2}))  # fmt: skip
    sup, out = supervisor(tmp_path, loaded)

    async def scenario() -> None:
        task = asyncio.ensure_future(sup.run())
        flaky = sup.children[1]
        await until(lambda: flaky.restarts >= 4)
        status, body = await sup.health()
        assert status == 503 and body["providers"]["flaky"]["up"] is False and body["status"] == "degraded"
        sup.stop()
        await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    log = out.getvalue()
    assert "flaky | child up" in log and "good | child up" in log
    assert "flaky | RUNNER: EXITED with code 3" in log and "restart 1 in 0.05s" in log and "restart 2 in 0.1s" in log
    assert "restart 4 in 0.2s" in log  # capped at max_seconds
    assert sup.children[0].restarts == 0 and all(c.state == "stopped" for c in sup.children)


def test_a_provider_that_cannot_buy_calls_makes_health_503_with_its_reason(tmp_path: Path) -> None:
    loaded = load_runner(runner(provider("good", free_port()), provider("broke", free_port(), mode="unavailable"),
                                stop_grace_seconds=0.5))  # fmt: skip
    sup, _ = supervisor(tmp_path, loaded)

    async def scenario() -> None:
        task = asyncio.ensure_future(sup.run())
        broke = sup.children[1]
        await until(lambda: sup.children[0].process is not None and broke.process is not None)

        async def reported() -> bool:
            await sup.health()
            return broke.state == "unavailable"

        await until(reported)
        status, body = await sup.health()
        assert status == 503 and body["status"] == "degraded"
        assert body["providers"]["broke"] == body["providers"]["broke"] | {"up": False, "state": "unavailable",
                                                                           "reason": "the breaker is open"}  # fmt: skip
        assert body["providers"]["good"]["up"] is True and "reason" not in body["providers"]["good"]
        assert broke.restarts == 0  # running but unable to buy is reported, not restarted
        sup.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())


def test_health_is_ok_when_every_provider_answers_and_stop_ends_every_child(tmp_path: Path) -> None:
    ports = free_port(), free_port()
    loaded = load_runner(runner(provider("a", ports[0]), provider("b", ports[1]), stop_grace_seconds=0.5))
    sup, out = supervisor(tmp_path, loaded)

    async def scenario() -> None:
        task = asyncio.ensure_future(sup.run())

        async def healthy() -> bool:
            return (await sup.health())[0] == 200

        await until(healthy)
        reader, writer = await asyncio.open_connection("127.0.0.1", loaded.health_port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        raw = await reader.read()
        head, _, body = raw.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 200") and json.loads(body)["providers"]["a"]["address"] == "0x" + "ab" * 20
        pids = [c.pid for c in sup.children]
        sup.stop()
        await asyncio.wait_for(task, 5)
        for pid in pids:
            assert pid is not None
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    asyncio.run(scenario())
    assert out.getvalue().count("RUNNER: stopped (exit code 0)") == 2


def test_a_child_that_ignores_sigterm_is_killed_after_the_grace_period(tmp_path: Path) -> None:
    loaded = load_runner(runner(provider("stubborn", free_port(), mode="stubborn"), stop_grace_seconds=0.3))
    sup, out = supervisor(tmp_path, loaded)

    async def scenario() -> None:
        task = asyncio.ensure_future(sup.run())
        await until(lambda: "stubborn | child up" in out.getvalue())
        sup.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert "killing" in out.getvalue() and "RUNNER: stopped (exit code -9)" in out.getvalue()


# ---- the lineup generator ----------------------------------------------------------------------------


def test_the_example_lineup_generates_a_valid_runner_config() -> None:
    warnings: list[str] = []
    result = generate(json.loads(EXAMPLE.read_text()), Directory.load(), warnings.append)
    assert not warnings
    loaded = load_runner(result)
    a = loaded.providers[0].config
    assert a["kms_key"] == "alias/example-provider-a" and a["public_endpoint"] == "http://127.0.0.1:9101"
    assert a["access"]["channel_store"] == "/data/providers/example-a/channels.json" and a["access"]["intent"] == "session"
    assert a["access"]["currencies"] == [USDC_E] and a["access_token_env"] == "VW_PROVIDER_TOKEN_EXAMPLE_A"
    assert loaded.providers[1].config["access"]["service"] == "openrouter"  # resolved from its URL
    assert "VW_PAYER_KEY (the upstream MPP payer key)" in variables(result)


def test_request_extra_comes_from_the_service_default_and_the_entry() -> None:
    lineup = json.loads(EXAMPLE.read_text())
    lineup["common"]["request_extra"] = {"openrouter": {"provider": {"sort": "throughput"}, "temperature": 0}}
    lineup["providers"][1]["request_extra"] = {"temperature": 0.2}
    lineup["providers"][1]["bare_answer"] = True
    result = generate(lineup, Directory.load(), lambda _: None)
    first, second = (entry["config"]["access"] for entry in result["providers"][:2])
    assert second["service"] == "openrouter"
    assert second["bare_answer"] is True and "bare_answer" not in first
    assert second["request_extra"] == {"provider": {"sort": "throughput"}, "temperature": 0.2}
    assert first["service"] == "openrouter" or "request_extra" not in first
    load_runner(result)


def test_a_service_outside_the_directory_is_named_by_its_url(monkeypatch: pytest.MonkeyPatch) -> None:
    lineup = json.loads(EXAMPLE.read_text())
    lineup["providers"][1] |= {
        "service": "elsewhere", "url": "https://models.example.com/v1/chat/completions", "intent": "charge",
        "token_field": "max_completion_tokens",
    }  # fmt: skip
    warnings: list[str] = []
    config = generate(lineup, Directory.load(), warnings.append)["providers"][1]["config"]
    assert len(warnings) == 1 and config["access"]["quote_at_start"] is True
    env = {"VW_PAYER_KEY": "0x" + "11" * 32}
    monkeypatch.setenv("VW_PAYER_KEY", env["VW_PAYER_KEY"])  # pympp reads it itself
    access, start_nano, kind = build_access(config["access"], env, quote_live=lambda service: 700)
    assert (start_nano, kind) == (700_000, "mpp")
    assert access.service.url == "https://models.example.com/v1/chat/completions"  # type: ignore[attr-defined]
    body = access.service.body("2+2")  # type: ignore[attr-defined]
    assert body["max_completion_tokens"] == 1024 and "max_tokens" not in body
    with pytest.raises(ConfigError, match="https"):
        build_access(config["access"] | {"url": "http://models.example.com/chat"}, env)
    with pytest.raises(ConfigError, match="token_field"):
        build_access(config["access"] | {"token_field": "model"}, env)
    lineup["providers"][1]["service"] = "openrouter"
    with pytest.raises(ConfigError, match="leave out the url"):
        generate(lineup, Directory.load(), lambda _: None)


def test_the_lineup_generator_refuses_what_the_directory_or_the_quotes_rule_out() -> None:
    lineup = json.loads(EXAMPLE.read_text())
    directory = Directory.load()

    def with_entry(**changes: Any) -> dict[str, Any]:
        return lineup | {"providers": [lineup["providers"][0] | changes]}

    for changes, message in (
        ({"service": "nowhere"}, "no MPP directory service"),
        ({"service": "deepseek"}, "does not list the session intent"),
        ({"currencies": [PATH_USD]}, "offer none of"),
        ({"limits": {"daily_cap": 2_000_000, "per_call_max": 100, "session_deposit_cap": 500_000}}, "over per_call_max"),
        ({"roles": ["boss"]}, "roles"),
        ({"key_env": "LOCAL"}, "exactly one"),
        ({"port": 9102}, "share the port"),
    ):
        entries = with_entry(**changes)
        if changes.get("port"):
            entries["providers"].append(lineup["providers"][1])
        with pytest.raises(ConfigError, match=message):
            generate(entries, directory, lambda _: None)
    warnings: list[str] = []
    generated = generate(with_entry(max_tokens=77), directory, warnings.append)
    assert warnings and "no recorded quote" in warnings[0]
    # Without a recorded quote the provider is told to read the live 402 at start, not to bid from per_call_max.
    assert generated["providers"][0]["config"]["access"]["quote_at_start"] is True
    assert "quote_at_start" not in generate(lineup, directory, lambda _: None)["providers"][0]["config"]["access"]


# ---- the session channel store -----------------------------------------------------------------------


def test_the_channel_store_survives_a_restart_and_refuses_a_damaged_file(tmp_path: Path) -> None:
    path = tmp_path / "a" / "channels.json"
    first = FileChannelKv(path)
    assert first.get("chan:x") is None
    first.set("chan:x", '{"deposit":"5"}')
    first.set("chan:y", "1")
    first.delete("chan:y")
    assert FileChannelKv(path).get("chan:x") == '{"deposit":"5"}' and FileChannelKv(path).get("chan:y") is None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert FileChannelKv(path).items() == {"chan:x": '{"deposit":"5"}'}
    path.write_text("{not json")
    with pytest.raises(ValueError, match="refusing to start"):
        FileChannelKv(path)


def test_a_session_provider_pins_its_currencies_and_keeps_its_channel_in_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEMPO_PRIVATE_KEY", KEY)
    env = {"TEMPO_PRIVATE_KEY": KEY}
    mpp = {"kind": "mpp", "service": "openrouter", "model": "openai/gpt-oss-120b", "intent": "session",
           "currencies": [USDC_E], "channel_store": str(tmp_path / "s" / "channels.json"),
           "limits": {"daily_cap": 2_000_000, "per_call_max": 20_000, "session_deposit_cap": 1_000_000}}  # fmt: skip
    access, _, _ = build_access(mpp, env)
    try:
        assert access.service.currencies == (USDC_E,)  # type: ignore[attr-defined]
        assert (tmp_path / "s").is_dir()
    finally:
        access.close()  # type: ignore[attr-defined]
    for currencies in ([], ["usdc"], "0x" + "00" * 20):
        with pytest.raises(ConfigError, match="currencies"):
            build_access(mpp | {"currencies": currencies}, env)
    (tmp_path / "s" / "channels.json").write_text("[]")
    with pytest.raises(ConfigError, match="channel store"):
        build_access(mpp, env)
