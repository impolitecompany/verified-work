"""Two copies of the service at once, as a deployment without downtime runs them, and the CDN in front."""

from __future__ import annotations

import dataclasses
import signal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from vw_service.app import create_app
from vw_service.config import ConfigError, Settings
from vw_service.instances import DEAD_SECONDS, Instances
from vw_service.serve import DrainingServer
from vw_service.store import Store


def settings_at(tmp_path: Path, **changes: Any) -> Settings:
    return dataclasses.replace(Settings(db_path=str(tmp_path / "overlap.sqlite3")), **changes)


def test_a_lease_is_held_by_one_copy_and_passes_on(tmp_path: Path) -> None:
    now = [1_000]
    database = Store(settings_at(tmp_path).database).database
    old, new = Instances(database, lambda: now[0]), Instances(database, lambda: now[0])
    assert old.lease("flush", 30) and old.lease("flush", 30) and not new.lease("flush", 30)
    old.release("flush")
    assert new.lease("flush", 30) and not old.lease("flush", 30)
    now[0] += 31  # the holder died without releasing it
    assert old.lease("flush", 30)


def test_a_second_benchmark_waits_for_the_other_copys_run(tmp_path: Path) -> None:
    from vw_service.benchmarks import BenchmarkCancelled, BenchmarkStore

    now = [1_000]
    database = Store(settings_at(tmp_path).database).database
    old, new = (BenchmarkStore(database, lambda: now[0], None, 7, instances=Instances(database, lambda: now[0])) for _ in range(2))
    first, second = old.create(1, 5, 9), new.create(1, 5, 9)
    assert first and second and old.may_start(first)
    assert not new.may_start(second)
    old.delete(first)  # deleted, but spending until it notices
    assert not new.may_start(second)
    old.stopped(first, 0)
    assert new.may_start(second)
    third = old.create(1, 5, 9)
    assert third and not old.may_start(third)
    now[0] += DEAD_SECONDS + 1  # the new copy died in its run
    assert old.may_start(third)
    with pytest.raises(BenchmarkCancelled):
        old.may_start(third)  # only a queued run starts


def test_the_bare_address_serves_people_and_programs(tmp_path: Path) -> None:
    client = TestClient(create_app(settings_at(tmp_path), providers=None))
    assert client.get("/").json()["openapi"] == "/openapi.json"
    page = client.get("/", headers={"Accept": "text/html,*/*"}, follow_redirects=False)
    assert page.status_code == 302 and page.headers["location"].startswith("https://impolite.io/docs")
    assert client.get("/readyz").json() == {"status": "ready"}


def test_the_cdn_adds_one_trusted_hop_only_with_its_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "e" * 40
    monkeypatch.setenv("VW_EDGE_SECRET", key)
    limited = settings_at(tmp_path, behind_proxy=True, rate_per_ip_per_minute=2)
    client = TestClient(create_app(limited, providers=None))

    def ask(forwarded: str, **headers: str) -> int:
        return client.get("/v1/info", headers={"X-Forwarded-For": forwarded, **headers}).status_code

    # Through the CDN the caller is the second address from the right; the last is the CDN itself.
    assert [ask("spoofed, 1.1.1.1, 9.9.9.9", **{"X-Impolite-Edge": key}) for _ in range(3)] == [200, 200, 429]
    assert ask("spoofed, 2.2.2.2, 9.9.9.9", **{"X-Impolite-Edge": key}) == 200
    # Without the key the last address counts, so naming another one before it gains nothing.
    assert [ask(f"{n}.1.1.1, 8.8.8.8", **{"X-Impolite-Edge": "guess"}) for n in range(3)] == [200, 200, 429]


def test_behind_the_cdn_the_visitor_is_the_one_cloudfront_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "e" * 40
    monkeypatch.setenv("VW_EDGE_SECRET", key)
    limited = settings_at(tmp_path, behind_proxy=True, client_ip_header="x-gateway-ip", rate_per_ip_per_minute=1)
    client = TestClient(create_app(limited, providers=None))

    def ask(viewer: str, secret: str = key, gateway: str = "9.9.9.9") -> int:
        headers = {"CloudFront-Viewer-Address": viewer, "X-Gateway-Ip": gateway, "X-Impolite-Edge": secret}
        return client.get("/v1/info", headers=headers).status_code

    # The gateway names the same CDN address for everyone; each visitor still has a limit of their own.
    assert [ask("1.1.1.1:4000"), ask("1.1.1.1:4001"), ask("2.2.2.2:4000")] == [200, 429, 200]
    # A caller past the CDN cannot name a visitor.
    assert [ask(f"3.3.3.{n}:1", secret="guess", gateway="8.8.8.8") for n in range(2)] == [200, 429]
    # One IPv6 network is one visitor.
    assert [ask("2001:db8:0:1::1:4000"), ask("2001:db8:0:1:ffff::2:4000"), ask("2001:db8:0:2::1:4000")] == [200, 429, 200]


def test_once_the_cdn_is_required_nothing_else_is_answered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    closed = settings_at(tmp_path, edge_required=True)
    monkeypatch.delenv("VW_EDGE_SECRET", raising=False)
    with pytest.raises(ConfigError):
        create_app(closed, providers=None)
    monkeypatch.setenv("VW_EDGE_SECRET", "e" * 40)
    client = TestClient(create_app(closed, providers=None))
    assert client.get("/v1/info").status_code == 403 and client.get("/healthz").status_code == 200
    assert client.get("/v1/info", headers={"X-Impolite-Edge": "e" * 40}).status_code == 200


def test_the_stop_signal_waits_for_the_drain_and_a_second_one_does_not() -> None:
    import uvicorn

    server = DrainingServer(uvicorn.Config("vw_service.app:app"))
    server.drain_seconds = 30.0
    server.handle_exit(signal.SIGTERM, None)
    assert not server.should_exit
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
