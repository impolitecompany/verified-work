"""Run several reference providers in one container, each its own `provider_cli serve` process.

    python -m vw_client.provider_runner check    --config providers.json   # validate, then `provider_cli check` each
    python -m vw_client.provider_runner serve    --config providers.json   # start and supervise them all
    python -m vw_client.provider_runner register --config providers.json [--only NAME ...]
    python -m vw_client.provider_runner health   [--port 9100]            # exit 0 when /healthz answers 200

`--config-env NAME` reads the same JSON from an environment variable instead of a file. The file holds
no secret: like a provider config it names environment variables, never their values.

    {
      "health": {"host": "127.0.0.1", "port": 9100},
      "restart": {"initial_seconds": 1, "max_seconds": 60, "reset_after_seconds": 60},
      "stop_grace_seconds": 10,
      "state_dir": "/data/providers",          where session channel stores go (one file per provider)
      "providers": [
        {"name": "gpt-oss", "config": { ... a provider_cli config, inline ... }},
        ...
      ]
    }

Rules checked before anything starts: names are unique and short; every provider listens on 127.0.0.1
on its own explicit port; every provider has its own signing key (`key_env` or `kms_key`) and its own
access token variable (`access_token_env`, so a restarted process keeps the token its registration
signed); chain 4217 needs `"allow_mainnet": true`, and a mainnet provider may not use recorded answers or
`allow_unfunded_jobs`. A session provider without `channel_store` gets `<state_dir>/<name>/channels.json`.

Each child gets the runner's environment minus the secrets other providers name, so one provider's
signing key or token is not in another's process. A child that exits is started again after a delay
that doubles from `initial_seconds` up to `max_seconds`, and falls back once a child has stayed up for
`reset_after_seconds`. SIGTERM or SIGINT stops every child (SIGTERM, then SIGKILL after
`stop_grace_seconds`) and the runner exits 0. Every line a child prints goes to stdout as `name | line`.

`GET /healthz` answers 200 when every provider's process is running and answers `GET /v1/provider` with
200, and 503 otherwise; the body names the state, pid, restart count and address of each provider. A
provider that runs but cannot buy a model call (its breaker is open, its daily cap is reached, or a spent
session channel cannot be replaced) answers `/v1/provider` with 503: its state is `unavailable` and the
body gives its reason. The runner does not restart it for that: a restart would reset its breaker and
its daily ledger, which are kept in memory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from .provider_cli import ConfigError

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
SECRET_FIELDS = ("key_env", "access_token_env", "rpc_url_env")
ACCESS_SECRET_FIELDS = ("payer_key_env", "api_key_env")
DEFAULT_STATE_DIR = "/data/providers"


@dataclass(frozen=True)
class Restart:
    initial_seconds: float = 1.0
    max_seconds: float = 60.0
    reset_after_seconds: float = 60.0


@dataclass(frozen=True)
class Provider:
    name: str
    config: dict[str, Any]
    port: int
    secrets: frozenset[str]  # names of the environment variables this provider's config reads


@dataclass(frozen=True)
class RunnerConfig:
    providers: tuple[Provider, ...]
    health_host: str = "127.0.0.1"
    health_port: int = 9100
    restart: Restart = Restart()
    stop_grace_seconds: float = 10.0

    def env_for(self, provider: Provider, base: Mapping[str, str]) -> dict[str, str]:
        """`base` without the secrets that only other providers name."""
        foreign = set().union(*(p.secrets for p in self.providers if p is not provider)) - provider.secrets
        return {key: value for key, value in base.items() if key not in foreign}


def _port(value: Any, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
        raise ConfigError(f"{what} must be a port number")
    return value


def _seconds(raw: Mapping[str, Any], name: str, default: float) -> float:
    value = raw.get(name, default)
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{name} must be a positive number of seconds")
    return float(value)


def load_runner(raw: Any) -> RunnerConfig:
    """Checks a runner config and fills in the defaults. Raises ConfigError on the first problem."""
    if not isinstance(raw, dict):
        raise ConfigError("the runner config must be a JSON object")
    health = raw.get("health") or {}
    health_port = _port(health.get("port", 9100), "health.port")
    restart_raw = raw.get("restart") or {}
    restart = Restart(
        _seconds(restart_raw, "initial_seconds", 1.0), _seconds(restart_raw, "max_seconds", 60.0),
        _seconds(restart_raw, "reset_after_seconds", 60.0),
    )  # fmt: skip
    if restart.initial_seconds > restart.max_seconds:
        raise ConfigError("restart.initial_seconds must not exceed restart.max_seconds")
    state_dir = Path(str(raw.get("state_dir") or DEFAULT_STATE_DIR))
    entries = raw.get("providers")
    if not isinstance(entries, list) or not entries:
        raise ConfigError("the runner config needs a non-empty 'providers' list")

    providers: list[Provider] = []
    seen: dict[str, dict[Any, str]] = {k: {} for k in ("name", "port", "key", "token", "store")}

    def unique(kind: str, value: Any, name: str, what: str) -> None:
        if value in seen[kind]:
            raise ConfigError(f"{name} and {seen[kind][value]} share {what} {value!r}")
        seen[kind][value] = name

    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("config"), dict):
            raise ConfigError("every provider needs a 'name' and an inline 'config' object")
        name = entry.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ConfigError(f"provider name {name!r} must be 1 to 32 of a-z, 0-9, '-' and '_'")
        unique("name", name, name, "the name")
        config: dict[str, Any] = json.loads(json.dumps(entry["config"]))  # a private copy
        listen = config.get("listen")
        if not isinstance(listen, dict) or listen.get("host") != "127.0.0.1":
            raise ConfigError(f"{name}: listen.host must be 127.0.0.1 (providers are reached inside the task only)")
        port = _port(listen.get("port"), f"{name}: listen.port")
        if port == health_port:
            raise ConfigError(f"{name}: listen.port is the health port")
        unique("port", port, name, "the port")
        kms_key, key_env = config.get("kms_key"), config.get("key_env")
        if bool(kms_key) == bool(key_env):
            raise ConfigError(f"{name}: name exactly one of key_env and kms_key")
        unique("key", ("kms", kms_key) if kms_key else ("env", key_env), name, "the signing key")
        token_env = config.get("access_token_env")
        if not isinstance(token_env, str) or not token_env:
            raise ConfigError(f"{name}: access_token_env is required, so that a restart keeps the registered token")
        unique("token", token_env, name, "the access token variable")
        access = config.get("access")
        if not isinstance(access, dict):
            raise ConfigError(f"{name}: the config needs 'access'")
        if key_env and key_env in {access.get(f) for f in ACCESS_SECRET_FIELDS}:
            raise ConfigError(f"{name}: the signing key and the payer key must be different variables")
        if config.get("chain_id") == 4217 and config.get("allow_mainnet") is not True:
            raise ConfigError(f"{name}: chain 4217 is Tempo mainnet and needs \"allow_mainnet\": true")
        if config.get("allow_mainnet") is True and (
            config.get("allow_unfunded_jobs") is True or access.get("kind") == "recorded"
        ):
            raise ConfigError(f"{name}: a mainnet provider may not use allow_unfunded_jobs or recorded answers")
        if access.get("kind") == "mpp" and access.get("intent") == "session":
            access.setdefault("channel_store", str(state_dir / name / "channels.json"))
            unique("store", str(access["channel_store"]), name, "the channel store")
        secrets = {str(config[f]) for f in SECRET_FIELDS if config.get(f)}
        secrets |= {str(access[f]) for f in ACCESS_SECRET_FIELDS if access.get(f)}
        if access.get("kind") == "mpp":
            secrets.add(str(access.get("payer_key_env", "TEMPO_PRIVATE_KEY")))
        providers.append(Provider(name, config, port, frozenset(secrets)))
    return RunnerConfig(
        tuple(providers), str(health.get("host", "127.0.0.1")), health_port, restart,
        _seconds(raw, "stop_grace_seconds", 10.0),
    )  # fmt: skip


def provider_command(config_path: Path, command: str = "serve") -> list[str]:
    return [sys.executable, "-u", "-m", "vw_client.provider_cli", command, "--config", str(config_path)]


async def _read_all(reader: asyncio.StreamReader, limit: int) -> bytes:
    """Reads until the peer closes (the probe asks for `Connection: close`) or `limit` bytes arrive."""
    chunks: list[bytes] = []
    size = 0
    while size < limit and (chunk := await reader.read(limit - size)):
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


@dataclass
class Child:
    provider: Provider
    config_path: Path
    # starting, running, unavailable (runs, but cannot buy a model call), waiting (to restart), stopped
    state: str = "starting"
    pid: int | None = None
    restarts: int = 0
    process: asyncio.subprocess.Process | None = None
    started: float = 0.0
    address: str | None = None
    reason: str | None = None  # why an unavailable provider cannot buy a call, from its 503


class Supervisor:
    """Starts every provider, restarts the ones that exit, stops them all on `stop()`."""

    def __init__(
        self,
        runner: RunnerConfig,
        workdir: Path,
        *,
        env: Mapping[str, str] | None = None,
        command: Callable[[Path], list[str]] = provider_command,
        out: TextIO | None = None,
    ) -> None:
        self.runner = runner
        self.env = dict(os.environ if env is None else env)
        self.command = command
        self.out = out or sys.stdout
        self.children = [Child(p, write_config(workdir, p)) for p in runner.providers]
        self._stop: asyncio.Event | None = None
        self._server: asyncio.Server | None = None

    def log(self, name: str, line: str) -> None:
        self.out.write(f"{name} | {line}\n")
        self.out.flush()

    async def run(self) -> None:
        self._stop = asyncio.Event()
        self._server = await asyncio.start_server(self._health, self.runner.health_host, self.runner.health_port)
        self.log("runner", f"{len(self.children)} providers; health on {self.runner.health_host}:{self.runner.health_port}/healthz")
        try:
            await asyncio.gather(*(self._supervise(child) for child in self.children))
        finally:
            self._server.close()
            await self._server.wait_closed()
        self.log("runner", "all providers stopped")

    def stop(self) -> None:
        if self._stop is not None and not self._stop.is_set():
            self.log("runner", "stopping every provider")
            self._stop.set()

    async def _supervise(self, child: Child) -> None:
        assert self._stop is not None
        name, restart = child.provider.name, self.runner.restart
        delay = restart.initial_seconds
        while not self._stop.is_set():
            child.state, child.started, child.address, child.reason = "starting", time.monotonic(), None, None
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.command(child.config_path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    env=self.runner.env_for(child.provider, self.env), start_new_session=True,
                )  # fmt: skip
            except OSError as error:
                self.log(name, f"RUNNER: could not start ({error})")
                process = None
            if process is not None:
                child.process, child.pid = process, process.pid
                self.log(name, f"RUNNER: started pid {process.pid} on port {child.provider.port}")
                assert process.stdout is not None
                pump = asyncio.ensure_future(self._pump(name, process.stdout))
                waiter = asyncio.ensure_future(process.wait())
                stopper = asyncio.ensure_future(self._stop.wait())
                await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
                if not waiter.done():
                    await self._terminate(child)
                stopper.cancel()
                code = await waiter
                await pump
                child.process, child.pid = None, None
                if self._stop.is_set():
                    self.log(name, f"RUNNER: stopped (exit code {code})")
                    break
                uptime = time.monotonic() - child.started
                if uptime >= restart.reset_after_seconds:
                    delay = restart.initial_seconds
                child.restarts += 1
                self.log(
                    name, f"RUNNER: EXITED with code {code} after {uptime:.1f}s; restart {child.restarts} in {delay:g}s"
                )  # fmt: skip
            child.state = "waiting"
            try:
                await asyncio.wait_for(self._stop.wait(), delay)
                break
            except TimeoutError:
                pass
            delay = min(delay * 2, restart.max_seconds)
        child.state = "stopped"

    async def _terminate(self, child: Child) -> None:
        process = child.process
        if process is None or process.returncode is not None:
            return
        process.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), self.runner.stop_grace_seconds)
        except TimeoutError:
            self.log(child.provider.name, f"RUNNER: no exit {self.runner.stop_grace_seconds:g}s after SIGTERM; killing")
            process.kill()

    async def _pump(self, name: str, stream: asyncio.StreamReader) -> None:
        while line := await stream.readline():
            self.log(name, line.decode(errors="replace").rstrip("\n"))

    async def probe(self, child: Child) -> bool:
        """Whether the child's process runs and answers GET /v1/provider with 200; records its address.
        A 503 means the process runs but cannot buy a model call (see `ProviderNode.unavailable`): the
        child is `unavailable`, with the reason it gave, and not up."""
        if child.process is None or child.process.returncode is not None:
            return False
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", child.provider.port), 2)
            writer.write(b"GET /v1/provider HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            raw = await asyncio.wait_for(_read_all(reader, 65536), 2)  # one read can stop before the body
            writer.close()
        except (OSError, TimeoutError):
            return False
        head, _, body = raw.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].split()
        if len(status) >= 2 and status[1] == b"503":
            child.state = "unavailable"
            try:
                child.reason = str(json.loads(body)["error"]["message"])[:300]
            except (ValueError, KeyError, TypeError):
                child.reason = None
            return False
        if len(status) < 2 or status[1] != b"200":
            return False
        child.state, child.reason = "running", None
        try:
            child.address = str(json.loads(body)["address"])
        except (ValueError, KeyError, TypeError):
            pass
        return True

    async def health(self) -> tuple[int, dict[str, Any]]:
        up = await asyncio.gather(*(self.probe(child) for child in self.children))
        report = {
            child.provider.name: {"up": ok, "state": child.state, "pid": child.pid, "restarts": child.restarts,
                                  "port": child.provider.port, "address": child.address}
            | ({"reason": child.reason} if not ok and child.reason else {})
            for child, ok in zip(self.children, up, strict=True)
        }  # fmt: skip
        healthy = all(up)
        return (200 if healthy else 503), {"status": "ok" if healthy else "degraded", "providers": report}

    async def _health(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readline(), 5)
            parts = request.decode(errors="replace").split()
            if len(parts) >= 2 and parts[0] == "GET" and parts[1].split("?")[0] == "/healthz":
                status, body = await self.health()
            else:
                status, body = 404, {"error": "not found"}
            data = json.dumps(body).encode()
            reason = {200: "OK", 404: "Not Found", 503: "Service Unavailable"}[status]
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
                f"Connection: close\r\n\r\n".encode() + data
            )  # fmt: skip
            await writer.drain()
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()


def write_config(workdir: Path, provider: Provider) -> Path:
    path = workdir / f"{provider.name}.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(provider.config, handle, indent=1)
    return path


def read_config(path: Path | None, env_name: str | None, env: Mapping[str, str]) -> RunnerConfig:
    try:
        if env_name:
            text = env.get(env_name, "")
            if not text:
                raise ConfigError(f"the environment variable {env_name} holds no runner config")
        elif path is not None:
            text = path.read_text()
        else:
            raise ConfigError("give --config or --config-env")
        return load_runner(json.loads(text))
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read the runner config: {error}") from None


def _each(runner: RunnerConfig, workdir: Path, command: str, only: Sequence[str], env: Mapping[str, str]) -> int:
    """Runs `provider_cli <command>` for each provider in turn, with that provider's environment."""
    import subprocess

    unknown = set(only) - {p.name for p in runner.providers}
    if unknown:
        print(f"error: no provider named {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    failed = []
    for provider in runner.providers:
        if only and provider.name not in only:
            continue
        print(f"== {provider.name}", flush=True)
        argv = provider_command(write_config(workdir, provider), command)
        if subprocess.run(argv, env=runner.env_for(provider, env), check=False).returncode != 0:
            failed.append(provider.name)
    if failed:
        print(f"failed: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


def health_check(host: str, port: int) -> int:
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=8) as response:
            return 0 if response.status == 200 else 1
    except (urllib.error.URLError, OSError):
        return 1


def main(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vw_client.provider_runner", description="Run several reference providers.")
    parser.add_argument("command", choices=("check", "serve", "register", "health"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--config-env", help="NAME of an environment variable holding the runner config JSON")
    parser.add_argument("--only", nargs="*", default=[], help="register: only these providers")
    parser.add_argument("--host", default="127.0.0.1", help="health: the runner's health host")
    parser.add_argument("--port", type=int, default=9100, help="health: the runner's health port")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    if args.command == "health":
        return health_check(args.host, args.port)
    try:
        runner = read_config(args.config, args.config_env, env)
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    workdir = Path(tempfile.mkdtemp(prefix="vw-providers-"))
    try:
        if args.command in ("check", "register"):
            return _each(runner, workdir, args.command, args.only, env)
        return asyncio.run(_serve(runner, workdir, env))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def _serve(runner: RunnerConfig, workdir: Path, env: Mapping[str, str]) -> int:
    supervisor = Supervisor(runner, workdir, env=env)
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, supervisor.stop)
    await supervisor.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
