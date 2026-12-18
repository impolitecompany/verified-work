"""The relayer must never be steered into the operator's own network by a provider endpoint.

DNS is a stand-in function and the network is an httpx mock transport that records where each
connection would go, so these tests show both what is refused and which address is dialled.
"""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from market_harness import TOKEN, ManualClock, key
from vw_client.bids import StandingBid
from vw_client.provider_server import ProviderNode, RecordedAccess, create_provider_app
from vw_client.settlement_backend import MemorySettlement

from vw_service.config import ConfigError, MarketConfig, Settings
from vw_service.errors import ApiError
from vw_service.market_store import MarketStore
from vw_service.relayer import MarketSettings, Relayer
from vw_service.safe_http import EndpointRefused, GuardedTransport, LocalEndpoints, guarded_client, is_public, vet
from vw_service.store import Store

PUBLIC = "93.184.216.34"
INTERNAL = {
    "loopback": "127.0.0.1",
    "private": "10.1.2.3",
    "metadata": "169.254.169.254",
    "v6 loopback": "::1",
    "v4 mapped loopback": "::ffff:127.0.0.1",
    "v4 mapped private": "::ffff:10.0.0.1",
    "unique local": "fd00::1",
    "link local v6": "fe80::1",
    "shared address space": "100.64.0.1",
    "unspecified": "0.0.0.0",
    "nat64 of metadata": "64:ff9b::a9fe:a9fe",
    "6to4 of private": "2002:0a00:0001::1",
    "broadcast": "255.255.255.255",
}


class Dns:
    """Host name -> addresses; each lookup is recorded."""

    def __init__(self, **names: list[str]) -> None:
        self.names, self.lookups = dict(names), 0

    def __call__(self, host: str, port: int) -> list[str]:
        self.lookups += 1
        if host not in self.names:
            raise OSError("no such host")
        return self.names[host]


class Network:
    """Stands for everything beyond the guard: records each request that would leave, answers as told."""

    def __init__(self, app: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self.reply: Any = None
        self._asgi = app

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.reply is not None:
            return self.reply
        if self._asgi is None:
            return httpx.Response(200, json={"ok": True})
        from starlette.testclient import TestClient

        inner = TestClient(self._asgi).request(
            request.method, request.url.path, content=request.content,
            headers={"content-type": "application/json", "authorization": request.headers.get("authorization", "")},
        )
        return httpx.Response(inner.status_code, content=inner.content, headers={"content-type": "application/json"})


@pytest.mark.parametrize("name", sorted(INTERNAL))
def test_addresses_inside_a_network_are_not_public(name: str) -> None:
    assert not is_public(INTERNAL[name]), name
    dns = Dns(**{"provider.example.com": [INTERNAL[name]]})
    with pytest.raises(EndpointRefused):
        vet("https://provider.example.com/x", False, dns)
    # The address written as a literal is refused the same way.
    literal = f"[{INTERNAL[name]}]" if ":" in INTERNAL[name] else INTERNAL[name]
    with pytest.raises(EndpointRefused):
        vet(f"https://{literal}/x", False)


def test_public_addresses_pass_and_one_private_address_among_several_refuses_the_name() -> None:
    assert is_public(PUBLIC) and is_public("2606:2800:220:1:248:1893:25c8:1946") and not is_public("not an address")
    assert vet("https://provider.example.com", False, Dns(**{"provider.example.com": [PUBLIC, "2606:2800:220:1::1"]})) == PUBLIC
    with pytest.raises(EndpointRefused):
        vet("https://provider.example.com", False, Dns(**{"provider.example.com": [PUBLIC, "10.0.0.8"]}))
    with pytest.raises(EndpointRefused):
        vet("https://provider.example.com", False, Dns(**{"provider.example.com": []}))
    with pytest.raises(EndpointRefused):
        vet("https://unknown.example.com", False, Dns())


def test_https_is_required_and_loopback_only_under_the_local_development_setting() -> None:
    dns = Dns(**{"provider.example.com": [PUBLIC]})
    for url in ("http://provider.example.com", "ftp://provider.example.com", "https://u:p@provider.example.com", "https://"):
        with pytest.raises(EndpointRefused):
            vet(url, True, dns)
    for url in ("http://127.0.0.1:8000", "https://localhost"):
        with pytest.raises(EndpointRefused):
            vet(url, False, dns)
        assert vet(url, True, dns) is None
    # The setting covers the literal loopback host only, not a name that resolves there.
    with pytest.raises(EndpointRefused):
        vet("https://provider.example.com", True, Dns(**{"provider.example.com": ["127.0.0.1"]}))
    with pytest.raises(EndpointRefused):
        vet("http://127.0.0.2:8000", True, dns)


def test_every_refusal_is_the_same_error() -> None:
    dns = Dns(**{"a.example.com": ["10.0.0.1"], "b.example.com": [PUBLIC]})
    messages = set()
    for url in ("https://a.example.com", "http://b.example.com", "https://nowhere.example.com", "https://127.0.0.1", "nonsense"):
        with pytest.raises(EndpointRefused) as refused:
            vet(url, False, dns)
        messages.add(str(refused.value))
    assert messages == {"endpoint refused"}


def test_the_connection_is_pinned_to_the_checked_address_with_the_original_host_and_server_name() -> None:
    dns, network = Dns(**{"provider.example.com": [PUBLIC]}), Network()
    client = guarded_client(resolver=dns, inner=httpx.MockTransport(network))
    assert client.post("https://provider.example.com:8443/v1/quote?x=1", json={"a": 1}).status_code == 200
    (sent,) = network.requests
    assert str(sent.url) == f"https://{PUBLIC}:8443/v1/quote?x=1"  # dialled by address: no second lookup can differ
    assert sent.headers["host"] == "provider.example.com:8443"
    assert sent.extensions["sni_hostname"] == "provider.example.com"  # the certificate is checked against the name
    assert dns.lookups == 1 and sent.content == b'{"a":1}'
    v6 = guarded_client(resolver=Dns(**{"six.example.com": ["2606:2800:220:1::5"]}), inner=httpx.MockTransport(network))
    v6.get("https://six.example.com/")
    assert network.requests[-1].url.host == "2606:2800:220:1::5" and network.requests[-1].headers["host"] == "six.example.com"


def test_every_request_is_checked_so_rebinding_after_the_first_call_is_refused() -> None:
    dns, network = Dns(**{"provider.example.com": [PUBLIC]}), Network()
    client = guarded_client(resolver=dns, inner=httpx.MockTransport(network))
    assert client.get("https://provider.example.com/v1/provider").status_code == 200
    dns.names["provider.example.com"] = ["169.254.169.254"]
    with pytest.raises(EndpointRefused):
        client.get("https://provider.example.com/v1/provider")
    assert len(network.requests) == 1 and dns.lookups == 2


def test_redirects_are_not_followed() -> None:
    dns, network = Dns(**{"provider.example.com": [PUBLIC]}), Network()
    network.reply = httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
    client = guarded_client(resolver=dns, inner=httpx.MockTransport(network))
    response = client.get("https://provider.example.com/v1/provider")
    assert response.status_code == 302 and len(network.requests) == 1
    assert client.follow_redirects is False and client.trust_env is False
    assert isinstance(client._transport, GuardedTransport)


# ---- the relayer ---------------------------------------------------------------------------------


class World:
    def __init__(self, tmp_path: Path, **addresses: list[str]) -> None:
        self.clock = ManualClock()
        self.backend = MemorySettlement(treasury=key("treasury").address, fee_bps=200, clock=self.clock)
        self.backend.set_token_allowed(TOKEN)
        self.node = ProviderNode(
            signer=key("provider:ssrf"), domain=self.backend.domain, token=TOKEN, task_classes=("arith",),
            roles=("low_cost",), family="openai", access=RecordedAccess({"q": ("42", 1000)}),
            bid=StandingBid(200, 1000), clock=self.clock, allow_unfunded_jobs=True,
        )  # fmt: skip
        self.dns = Dns(**addresses)
        self.network = Network(create_provider_app(self.node))
        config = MarketConfig(settlement_address="0x" + self.backend.address.hex(), backend="memory")
        settings = Settings(db_path=str(tmp_path / "m.sqlite3"), task_classes=("arith",), mode="market", market=config)
        store = Store(settings.database, clock=self.clock)
        self.relayer = Relayer(
            settings=settings, market=MarketSettings(token=TOKEN, auto_approve=True, quote_cache_seconds=0), store=store,
            market_store=MarketStore(store.database, clock=self.clock), backend=self.backend, resolver=self.dns,
            transport=httpx.MockTransport(self.network), rng=random.Random(0), clock=self.clock,
        )  # fmt: skip

    def register(self, endpoint: str) -> Any:
        self.clock.advance(1)
        return self.relayer.register(self.node.registration(endpoint))


@pytest.mark.parametrize("name", ["loopback", "private", "metadata", "v6 loopback", "v4 mapped loopback"])
def test_registration_refuses_a_name_that_resolves_inside_and_never_connects(tmp_path: Path, name: str) -> None:
    world = World(tmp_path, **{"provider.example.com": [INTERNAL[name]]})
    with pytest.raises(ApiError) as refused:
        world.register("https://provider.example.com")
    assert (refused.value.status, refused.value.code) == (400, "endpoint_unusable")
    assert world.network.requests == []


def test_registration_gives_one_answer_for_every_probe_failure(tmp_path: Path) -> None:
    world = World(tmp_path, **{"provider.example.com": [PUBLIC], "inside.example.com": ["10.0.0.9"]})
    seen = set()

    def attempt(endpoint: str, reply: httpx.Response | Exception | None = None) -> None:
        world.network.reply = reply
        with pytest.raises(ApiError) as refused:
            world.register(endpoint)
        seen.add((refused.value.status, refused.value.code, refused.value.message))

    attempt("https://inside.example.com")  # resolves to a private address
    attempt("https://unknown.example.com")  # does not resolve
    attempt("http://provider.example.com")  # not https
    attempt("http://127.0.0.1:9")  # loopback without the development setting
    attempt("https://provider.example.com", httpx.Response(302, headers={"Location": "http://10.0.0.9/"}))  # a redirect
    attempt("https://provider.example.com", httpx.Response(200, text="<html>an internal page</html>"))
    attempt("https://provider.example.com", httpx.Response(500, json={"error": {"code": "boom", "message": "secret detail"}}))
    attempt("https://provider.example.com", httpx.Response(200, json={"protocol": "vw-provider/1", "address": "0x" + "ab" * 20}))
    assert len(seen) == 1 and "secret detail" not in str(seen)
    # The redirect was not followed: only requests to the vetted public address ever left.
    assert {request.url.host for request in world.network.requests} == {PUBLIC}
    world.network.reply = None
    assert world.register("https://provider.example.com").status == "approved"


def test_rebinding_between_registration_and_use_is_refused_on_every_kind_of_call(tmp_path: Path) -> None:
    world = World(tmp_path, **{"provider.example.com": [PUBLIC]})
    world.register("https://provider.example.com")
    row = world.relayer.db.providers("approved")[0]
    assert world.relayer._quote(row, "arith") is not None  # works while the name is public
    before = len(world.network.requests)
    assert all(request.url.host == PUBLIC for request in world.network.requests)

    world.dns.names["provider.example.com"] = ["127.0.0.1"]  # the name now points inside
    from vw_client.provider_protocol import CommitReply, ProtocolError
    from vw_client.settlement import JobAuthorization

    client = world.relayer._client(row.endpoint)
    auth = JobAuthorization(
        key("caller").address, 1, TOKEN, world.node.address, key("b").address, key("m").address, key("t").address,
        bytes(32), bytes(32), 10, 10, 10, 10, 200, 0, 100, 2_000_000_000, 2_000_000_100,
    )  # fmt: skip
    commit = CommitReply(bytes(32), 1, b"\x01" * 32, b"\x02" * 65)
    calls = {
        "info": lambda: client.info(),
        "quote": lambda: client.quote("arith"),
        "commit": lambda: client.commit(auth, b"\x00" * 65, "q", "arith"),
        "reveal": lambda: client.reveal(bytes(32), commit),
        "trusted": lambda: client.trusted(auth, b"\x00" * 65, "q", "arith", commit, commit),
        "mid": lambda: client.mid(auth, b"\x00" * 65, "q", "arith", commit, commit),
    }
    client.settled(bytes(32))  # best effort by design: it swallows the failure, and still sends nothing
    for name, call in calls.items():
        with pytest.raises(ProtocolError) as failed:
            call()
        assert failed.value.code == "unreachable", name
    assert world.relayer._quote(row, "arith") is None
    assert len(world.network.requests) == before  # nothing left the guard after the rebind


# ---- the operator's own local providers (VW_MARKET_LOCAL_PROVIDER_ENDPOINTS) ----------------------


def test_only_literal_loopback_addresses_with_an_explicit_port_can_be_listed() -> None:
    LocalEndpoints(["http://127.0.0.1:9001", "http://127.0.0.1:9000/p1", "http://[::1]:9002"])
    for bad in (
        "http://localhost:9001", "https://127.0.0.1:9001", "http://127.0.0.1", "http://127.0.0.1:0",
        "http://10.0.0.5:9001", "http://169.254.169.254:80", "http://provider.example.com:9001",
        "http://127.0.0.1:9001/", "http://127.0.0.1:9001/p1/", "http://127.0.0.1:9001/a/../b", "http://u@127.0.0.1:9001",
        "http://127.0.0.1:9001?x=1", "http://127.0.0.1:9001#f", "http://127.1:9001", "http://[::ffff:127.0.0.1]:9001", "",
    ):  # fmt: skip
        with pytest.raises(ValueError):
            LocalEndpoints([bad])
    with pytest.raises(ConfigError):
        MarketConfig(settlement_address="0x" + "11" * 20, backend="memory", local_provider_endpoints=("http://localhost:9001",))


def test_a_listed_local_endpoint_is_matched_exactly_at_registration_and_on_every_call() -> None:
    local = LocalEndpoints(["http://127.0.0.1:9001", "http://127.0.0.1:9000/p1"])
    assert local.registered("http://127.0.0.1:9001") and local.registered("http://127.0.0.1:9000/p1")
    for other in (
        "http://127.0.0.1:9002", "http://127.0.0.1:9001/x", "http://127.0.0.1:9001/", "http://localhost:9001",
        "http://127.0.0.1:9000", "http://127.0.0.1:9000/p2", "http://127.0.0.1:9000/p1/v1/quote", "http://127.0.0.2:9001",
        "https://127.0.0.1:9001",
    ):  # fmt: skip
        assert not local.registered(other), other
    assert vet("http://127.0.0.1:9001/v1/quote", False, None, local) is None
    assert vet("http://127.0.0.1:9000/p1/v1/commit", False, None, local) is None
    for refused in (
        "http://127.0.0.1:9001", "http://127.0.0.1:9002/v1/quote", "http://127.0.0.1:9001/x/v1/quote",
        "http://127.0.0.1:9001/v1/quote/x", "http://127.0.0.1:9001/v1/../admin", "http://127.0.0.1:9001/admin",
        "http://localhost:9001/v1/quote", "http://127.0.0.1:9000/p1x/v1/quote", "http://127.0.0.1:9000/v1/quote",
        "http://127.0.0.1:9001/v1/quote?x=1", "http://[::1]:9001/v1/quote",
    ):  # fmt: skip
        with pytest.raises(EndpointRefused):
            vet(refused, False, None, local)


def test_a_listed_local_endpoint_is_called_directly_and_its_redirects_are_not_followed() -> None:
    network = Network()
    network.reply = httpx.Response(302, headers={"Location": "http://127.0.0.1:9002/v1/quote"})
    client = guarded_client(inner=httpx.MockTransport(network), local=LocalEndpoints(["http://127.0.0.1:9001"]))
    response = client.post("http://127.0.0.1:9001/v1/quote", json={})
    assert response.status_code == 302 and [str(r.url) for r in network.requests] == ["http://127.0.0.1:9001/v1/quote"]
    with pytest.raises(EndpointRefused):  # where the redirect pointed is refused when asked for directly
        client.post("http://127.0.0.1:9002/v1/quote", json={})
    assert len(network.requests) == 1


def test_the_relayer_registers_and_calls_listed_local_providers_and_refuses_every_other_loopback(tmp_path: Path) -> None:
    from market_harness import running_market
    from test_market_api import AGREE, specs

    with running_market(tmp_path, specs(), register=False) as market:
        endpoints = {name: provider.endpoint for name, provider in market.providers.items()}
        listed = tuple(endpoints[name] for name in ("a", "b", "mid", "top"))
        relayer = Relayer(
            settings=market.settings, store=market.store, market_store=market.market_store, backend=market.backend,
            market=replace(market.relayer.market, allow_loopback_http=False, local_provider_endpoints=listed),
            rng=random.Random(0), clock=market.clock,
        )  # fmt: skip
        try:
            for name in ("a", "b", "mid", "top"):
                market.clock.advance(1)
                node = market.providers[name].node
                assert relayer.register(node.registration(endpoints[name])).status == "approved"
            c = market.providers["c"]
            port = endpoints["c"].rsplit(":", 1)[1]
            for unlisted in (
                endpoints["c"], f"http://localhost:{port}", endpoints["a"] + "/other", endpoints["a"] + "/",
                endpoints["a"].replace("127.0.0.1", "localhost"),
            ):  # fmt: skip
                market.clock.advance(1)
                with pytest.raises(ApiError) as refused:
                    relayer.register(c.node.registration(unlisted))
                assert refused.value.code == "endpoint_unusable", unlisted
            result = relayer.answer_custodial(
                market.caller, AGREE, "arith", relayer.worst_case("arith"), key_id=None, origin="operator"
            )
            assert result.answer == "42" and result.status == "agreed"

            # Every call is checked again: a provider whose endpoint is no longer listed is not called.
            narrower = Relayer(
                settings=market.settings, store=market.store, market_store=market.market_store, backend=market.backend,
                market=replace(relayer.market, local_provider_endpoints=listed[1:]), rng=random.Random(0), clock=market.clock,
            )  # fmt: skip
            try:
                row = next(row for row in narrower.db.providers("approved") if row.endpoint == endpoints["a"])
                assert narrower._quote(row, "arith") is None
                calls_before = market.providers["a"].access.calls
                with pytest.raises(EndpointRefused):
                    narrower._http.get(endpoints["a"] + "/v1/provider")
                assert market.providers["a"].access.calls == calls_before
            finally:
                narrower.close()
        finally:
            relayer.close()
