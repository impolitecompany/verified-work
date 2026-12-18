"""Session channels that reach their cap are closed and replaced while the provider runs, and the provider
reports when it cannot buy a call. pympp's real session method signs every open, voucher and close here;
only the on-chain open transaction is stubbed, and the MPP service is an `httpx.MockTransport`. Nothing
is paid and nothing reaches the network."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from mpp import Challenge, Credential
from mpp.methods.tempo import TempoAccount
from mpp.methods.tempo.session import _chain
from mpp.methods.tempo.session._channel import compute_channel_id
from mpp.methods.tempo.session._protocol import ChannelDescriptor
from starlette.testclient import TestClient

from vw_client.mpp_access import (
    TEMPO_TESTNET,
    USDC_E,
    FileChannelKv,
    MppAccess,
    SessionChannels,
    SpendLedger,
    SpendLimits,
    UpstreamService,
)
from vw_client.provider_server import ModelFailure, ModelReply, ProviderNode, create_provider_app

URL = "https://session.mpp.example/v1/chat/completions"
REALM = "session.mpp.example"
PAYEE = "0xca4e835F803cB0b7C428222B3A3B98518d4779Fe"
KEY = "0x" + "22" * 32  # a throwaway test key, never funded
LIMITS = SpendLimits(daily_cap=100_000, per_call_max=400, session_deposit_cap=900)
PRICE = 300  # two calls fit in one channel (300, 600); then 600 + per_call_max > 900: spent after two


class SessionService:
    """An MPP service that offers one session challenge, accepts opens and vouchers, and answers a
    cooperative close with 204. Records what it was sent."""

    def __init__(self) -> None:
        self.unpaid = 0
        self.actions: list[tuple[str, str, int]] = []  # action, channel id, cumulative amount
        self.close_status = 204
        self.hold: threading.Event | None = None
        self._lock = threading.Lock()

    def challenge(self) -> Challenge:
        return Challenge.create(
            secret_key="test-secret", realm=REALM, method="tempo", intent="session",
            request={"amount": str(PRICE), "currency": USDC_E, "recipient": PAYEE, "suggestedDeposit": "900",
                     "methodDetails": {"chainId": TEMPO_TESTNET, "sessionProtocol": "v2", "feePayer": True}},
        )  # fmt: skip

    def closes(self) -> list[tuple[str, str, int]]:
        return [a for a in self.actions if a[0] == "close"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("authorization", "")
        if not authorization.startswith("Payment "):
            with self._lock:
                self.unpaid += 1
            header = self.challenge().to_www_authenticate(REALM)
            return httpx.Response(402, headers=[("www-authenticate", header)], json={"type": "payment-required"})
        payload = Credential.from_authorization(authorization).payload
        action = str(payload["action"])
        with self._lock:
            self.actions.append((action, str(payload["channelId"]), int(payload.get("cumulativeAmount", 0))))
        if action == "close":
            return httpx.Response(self.close_status)
        if self.hold is not None:
            self.hold.wait(20)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ANSWER: 4"}}]})


@pytest.fixture
def no_chain(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stubs the signed open transaction (it would read nonces and fees from a Tempo RPC). Everything
    else, the voucher and close signatures included, is pympp's own code. Returns the opened ids."""
    opened: list[str] = []

    async def build_open_transaction(account: Any, **kwargs: Any) -> tuple[str, ChannelDescriptor, str]:
        descriptor = ChannelDescriptor(
            payer=account.address, payee=kwargs["payee"], operator=kwargs["operator"], token=kwargs["token"],
            salt="0x" + os.urandom(32).hex(), authorized_signer=kwargs["authorized_signer"] or account.address,
            expiring_nonce_hash="0x" + os.urandom(32).hex(),
        )  # fmt: skip
        channel_id = compute_channel_id(descriptor, chain_id=kwargs["chain_id"], escrow=kwargs["escrow"])
        opened.append(channel_id)
        return "0x" + "ab" * 64, descriptor, channel_id

    monkeypatch.setattr(_chain, "build_open_transaction", build_open_transaction)
    return opened


def session_access(service: SessionService, kv: FileChannelKv | None = None) -> MppAccess:
    upstream = UpstreamService(
        service="sessiontest", url=URL, model="m", intent="session", chain_id=TEMPO_TESTNET, currencies=(USDC_E,)
    )
    channels = SessionChannels(account=TempoAccount.from_key(KEY), service=upstream, limits=LIMITS, kv=kv)
    return MppAccess(
        upstream, [channels.client_method], SpendLedger(LIMITS), inner=httpx.MockTransport(service), channels=channels
    )


def test_a_channel_at_its_cap_is_closed_cooperatively_and_the_next_call_opens_a_new_one(no_chain: list[str]) -> None:
    service = SessionService()
    access = session_access(service)
    assert access.channels is not None
    try:
        for _ in range(2):
            assert access.answer("2+2", "arith").text == "4"
        first = no_chain[0]
        assert [a[0] for a in service.actions] == ["open", "voucher"] and service.actions[-1][2] == 600
        assert [e.channel_id for e in access.channels.spent()] == [first]  # 600 + 400 > 900
        assert access.unavailable() is None  # a spent channel is replaced on the next call: not a fault

        reply = access.answer("2+2", "arith")  # without the replacement pympp would refuse this voucher
        assert reply.text == "4"
        assert service.closes() == [("close", first, 600)]  # closed at what its vouchers authorized
        assert len(no_chain) == 2 and no_chain[1] != first and service.actions[-1] == ("open", no_chain[1], PRICE)
        [closed] = access.channels.closes
        assert closed.channel_id == first and closed.closed and (closed.cumulative, closed.deposit) == (600, 900)
        assert access.channels.spent() == [] and access.ledger.consecutive_refusals("sessiontest") == 0
    finally:
        access.close()


def test_a_close_the_service_refuses_still_drops_the_channel(no_chain: list[str], tmp_path: Path) -> None:
    service = SessionService()
    service.close_status = 500
    path = tmp_path / "channels.json"
    access = session_access(service, FileChannelKv(path))
    assert access.channels is not None
    try:
        for _ in range(3):
            assert access.answer("2+2", "arith").text == "4"
        [closed] = access.channels.closes
        assert not closed.closed and "500" in closed.detail  # its 300 of unauthorized deposit stays in escrow
        stored = [json.loads(v)["channelId"] for v in FileChannelKv(path).items().values()]
        assert stored == [no_chain[1]]  # only the new channel is kept
    finally:
        access.close()


def test_a_spent_channel_left_by_an_earlier_process_is_closed_on_the_first_call(no_chain: list[str], tmp_path: Path) -> None:
    service = SessionService()
    path = tmp_path / "channels.json"
    earlier = session_access(service, FileChannelKv(path))
    try:
        earlier.answer("2+2", "arith")
        earlier.answer("2+2", "arith")
    finally:
        earlier.close()
    restarted = session_access(service, FileChannelKv(path))  # finds the spent channel in the file
    assert restarted.channels is not None
    try:
        assert [e.channel_id for e in restarted.channels.spent()] == [no_chain[0]]
        assert restarted.answer("2+2", "arith").text == "4"
        assert service.closes() == [("close", no_chain[0], 600)] and len(no_chain) == 2
    finally:
        restarted.close()


def test_calls_in_flight_close_a_spent_channel_once(no_chain: list[str]) -> None:
    service = SessionService()
    access = session_access(service)
    channels = access.channels
    assert channels is not None
    try:
        access.answer("2+2", "arith")
        access.answer("2+2", "arith")
        replies: list[ModelReply | ModelFailure] = []

        def ask() -> None:
            try:
                replies.append(access.answer("2+2", "arith"))
            except ModelFailure as failure:
                replies.append(failure)

        threads = [threading.Thread(target=ask) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert all(isinstance(r, ModelReply) for r in replies) and len(replies) == 6
        closed = [c[1] for c in service.closes()]
        # Two calls per channel: the six calls opened three more channels and closed each spent one once.
        assert len(no_chain) == 4 and closed == no_chain[:3] and len(set(closed)) == len(closed)
        # Two closes started together on pympp's loop: the per-channel lock lets one through, the other
        # finds the channel already gone and does nothing.
        access.answer("2+2", "arith")
        while not channels.spent():
            access.answer("2+2", "arith")
        before = len(service.closes())

        async def both() -> list[Any]:
            body = access.service.body("x")
            return list(await asyncio.gather(*(channels.close_spent(URL, body, access._send_unpaid) for _ in range(2))))

        results = asyncio.run_coroutine_threadsafe(both(), access._loop).result(30)
        assert sorted(len(r) for r in results) == [0, 1] and len(service.closes()) == before + 1
    finally:
        access.close()


def test_a_provider_that_cannot_buy_a_call_is_unhealthy(no_chain: list[str]) -> None:
    service = SessionService()
    access = session_access(service)
    channels = access.channels
    assert channels is not None
    try:
        assert access.unavailable() is None
        for _ in range(access.ledger.max_consecutive_refusals):
            access.ledger.refused("sessiontest")
        assert "breaker" in (access.unavailable() or "")
        access.ledger.delivered("sessiontest")
        assert access.unavailable() is None
        access.ledger.reserve(LIMITS.per_call_max)
        assert access.unavailable() is None
        for _ in range((LIMITS.daily_cap - 2 * LIMITS.per_call_max) // LIMITS.per_call_max + 1):
            access.ledger.reserve(LIMITS.per_call_max)
        assert "daily cap" in (access.unavailable() or "")
    finally:
        access.close()
    # A spent channel whose last top-up has an unknown outcome: pympp will not replace it.
    service = SessionService()
    access = session_access(service)
    channels = access.channels
    assert channels is not None
    try:
        access.answer("2+2", "arith")
        access.answer("2+2", "arith")

        async def mark_uncertain() -> None:
            from mpp.methods.tempo.session.client._store import persist_channel

            [entry] = channels.spent()
            await persist_channel(channels.store, entry.copy(uncertain_top_up=True))

        asyncio.run_coroutine_threadsafe(mark_uncertain(), access._loop).result(10)
        access.answer("2+2", "arith")  # 900 still fits the cap at this price, but not at per_call_max
        assert service.closes() == [] and len(no_chain) == 1
        assert "cannot be replaced" in (access.unavailable() or "")
    finally:
        access.close()


class Unavailable:
    def __init__(self) -> None:
        self.reason: str | None = None

    def answer(self, prompt: str, task_class: str) -> ModelReply:
        raise ModelFailure("not used")

    def unavailable(self) -> str | None:
        return self.reason


def test_v1_provider_answers_503_with_the_reason_while_no_call_can_be_bought() -> None:
    from vw_client.bids import StandingBid
    from vw_client.canonical import keccak256
    from vw_client.settlement import Domain, LocalSigner

    access = Unavailable()
    node = ProviderNode(
        signer=LocalSigner(keccak256(b"session-health")), domain=Domain(31337, bytes(20)), token=bytes(20),
        task_classes=("arith",), roles=("low_cost",), family="test", access=access,
        bid=StandingBid(250, 1_000), allow_unfunded_jobs=True,
    )  # fmt: skip
    http = TestClient(create_provider_app(node))
    assert http.get("/v1/provider").status_code == 200
    access.reason = "the breaker for sessiontest is open until 123 (unix time)"
    refused = http.get("/v1/provider")
    assert refused.status_code == 503 and refused.json()["error"] == {"code": "unavailable", "message": access.reason}
    access.reason = None
    assert http.get("/v1/provider").status_code == 200
