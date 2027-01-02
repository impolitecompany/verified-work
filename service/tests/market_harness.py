"""A whole provider market on localhost, for tests: reference provider servers under uvicorn, a
relayer, the in-memory settlement backend and one manual clock they all share. Nothing leaves the
machine and nothing is paid: answers and costs are recorded ones.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from vw_client.bids import BidPolicy, StandingBid
from vw_client.canonical import keccak256
from vw_client.chat import ChatResult, ChatTerms
from vw_client.provider_server import (
    JobCheck,
    Limits,
    ModelFailure,
    ModelReply,
    ProviderNode,
    TurnOverLimit,
    create_provider_app,
)
from vw_client.settlement import LocalSigner, Signer
from vw_client.settlement_backend import MemorySettlement

from vw_service.config import MarketConfig, Settings
from vw_service.market_store import MarketStore
from vw_service.relayer import MarketSettings, Relayer
from vw_service.store import Store

TOKEN = bytes.fromhex("20c0000000000000000000006a37da5c996874be")
FEE_BPS = 200


class ManualClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


def key(name: str) -> Signer:
    """A throwaway key derived from a fixed string. Never funded anywhere."""
    return LocalSigner(keccak256(f"vw-market-test:{name}".encode()))


class TableAccess:
    """Recorded answers: prompt -> (text, cost in nano-dollars), plus what a purchase would report."""

    def __init__(self, answers: Mapping[str, tuple[str, int]], service: str | None = None) -> None:
        self.answers = dict(answers)
        self.service = service
        self.calls = 0
        self.purchases: dict[str, tuple[int, bool]] = {}
        self.fail = False
        self.chats: list[dict[str, Any]] = []  # the chat requests this access was given
        self.delay = 0.0
        self.seconds: list[float | None] = []  # how long each chat request said its relayer still waits

    def answer(self, prompt: str, task_class: str) -> ModelReply:
        self.calls += 1
        if self.fail or prompt not in self.answers:
            raise ModelFailure("no recorded answer")
        text, cost = self.answers[prompt]
        upstream: tuple[tuple[str, str], ...] = ()
        if self.service:
            reference = "0x" + keccak256(f"{self.service}:{prompt}".encode()).hex()
            self.purchases[reference] = (-(-cost // 1000), bool(text))
            upstream = tuple(sorted({
                "service": self.service, "intent": "charge", "amount": str(-(-cost // 1000)), "currency": "0x" + TOKEN.hex(),
                "recipient": "0x" + "00" * 20, "reference": reference, "confirmed": "true",
            }.items()))  # fmt: skip
        if not text:
            raise ModelFailure("the recorded call has no answer", cost, upstream)
        return ModelReply(text, cost, upstream)

    def chat(
        self, request: Mapping[str, Any], max_tokens: int, most_cost_nano: int, seconds: float | None = None
    ) -> ChatResult:
        """A turn from the same table, keyed by the last user message. A recorded text that starts with
        "CALL " is a tool call: the name, then the arguments. `delay` makes the model slow."""
        self.calls += 1
        self.chats.append(dict(request) | {"max_tokens": max_tokens})
        self.seconds.append(seconds)
        last = next((m.get("content") for m in reversed(request["messages"]) if m.get("role") == "user"), None)
        if self.fail or not isinstance(last, str) or last not in self.answers:
            raise ModelFailure("no recorded turn")
        text, cost = self.answers[last]
        if cost > most_cost_nano:
            raise TurnOverLimit(f"the turn costs {cost}, the limit allows {most_cost_nano}")
        if self.delay:
            time.sleep(self.delay)
        if not text:
            raise ModelFailure("the recorded turn is empty", cost)
        if text.startswith("CALL "):
            name, _, arguments = text[5:].partition(" ")
            call = {"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments or "{}"}}
            return ChatResult({"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls", 900, 20, cost)
        return ChatResult({"role": "assistant", "content": text}, "stop", 900, len(text), cost)


@dataclass
class ProviderSpec:
    name: str
    family: str
    roles: tuple[str, ...]
    answers: Mapping[str, tuple[str, int]]
    initial_cost_nano: int
    kind: str = "wrapped"
    service: str | None = "recorded"
    chat: ChatTerms | None = None  # set: the provider serves chat turns
    model: str = ""
    operator: str = ""


@dataclass
class RunningProvider:
    spec: ProviderSpec
    signer: Signer
    node: ProviderNode
    access: TableAccess
    endpoint: str
    server: uvicorn.Server
    thread: threading.Thread

    @property
    def address(self) -> bytes:
        return self.signer.address

    @property
    def hex(self) -> str:
        return "0x" + self.signer.address.hex()


@dataclass
class Market:
    clock: ManualClock
    backend: MemorySettlement
    store: Store
    market_store: MarketStore
    relayer: Relayer
    settings: Settings
    providers: dict[str, RunningProvider]
    caller: Signer
    treasury: Signer
    http: httpx.Client
    extra: dict[str, Any] = field(default_factory=dict)

    def fund(self, account: bytes, amount: int, lock_seconds: int = 20 * 86_400) -> None:
        self.backend.deposit(account, TOKEN, amount)
        until = int(self.clock()) + lock_seconds
        if self.backend.locked_until(TOKEN, account) < until:
            self.backend.lock(account, TOKEN, until)


def serve(app: Any) -> tuple[uvicorn.Server, threading.Thread, str]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the provider server did not start")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, f"http://127.0.0.1:{port}"


@contextmanager
def running_market(
    tmp_path: Path,
    specs: list[ProviderSpec],
    *,
    task_classes: tuple[str, ...] = ("arith", "string", "trace"),
    seed: int = 0,
    caller_credit: int = 10**12,
    bid_policy: BidPolicy | None = None,
    register: bool = True,
    operator_key_ids: tuple[int, ...] = (),
    **market_overrides: Any,
) -> Iterator[Market]:
    clock = ManualClock()
    treasury, caller = key("treasury"), key("caller")
    backend = MemorySettlement(treasury=treasury.address, fee_bps=FEE_BPS, clock=clock)
    backend.set_token_allowed(TOKEN)
    config = MarketConfig(
        settlement_address="0x" + backend.address.hex(), backend="memory", allow_loopback_http=True,
        operator_key_ids=operator_key_ids, stats_cache_seconds=0, jobs_per_ip_per_minute=100_000,
    )  # fmt: skip
    settings = Settings(db_path=str(tmp_path / "market.sqlite3"), task_classes=task_classes, mode="market", market=config)
    store = Store(settings.database, clock=clock)
    market_store = MarketStore(store.database, clock=clock)
    http = httpx.Client(timeout=30.0)
    market_settings = MarketSettings(
        **{"token": TOKEN, "allow_loopback_http": True, "auto_approve": True, "quote_cache_seconds": 0, **market_overrides}
    )
    relayer = Relayer(
        settings=settings, market=market_settings, store=store, market_store=market_store, backend=backend,
        rng=random.Random(seed), clock=clock,
    )  # fmt: skip
    running: dict[str, RunningProvider] = {}
    try:
        for spec in specs:
            signer = key(f"provider:{spec.name}")
            access = TableAccess(spec.answers, spec.service)
            node = ProviderNode(
                signer=signer, domain=backend.domain, token=TOKEN, task_classes=task_classes, roles=spec.roles,
                family=spec.family, access=access, bid=StandingBid(FEE_BPS, spec.initial_cost_nano, bid_policy),
                clock=clock, outcome_source=backend.settled_event,
                funds_check=JobCheck(backend), limits=Limits(max_open_exposure=10**9, max_open_jobs=10**6),
                chat=spec.chat, model=spec.model, name=spec.operator,
            )  # fmt: skip
            server, thread, endpoint = serve(create_provider_app(node))
            running[spec.name] = RunningProvider(spec, signer, node, access, endpoint, server, thread)
            if "trusted" in spec.roles:
                backend.set_trusted_provider(signer.address)
            if "mid" in spec.roles:
                backend.set_mid_provider(signer.address)
            if register:
                relayer.register(node.registration(endpoint), kind=spec.kind)
        market = Market(clock, backend, store, market_store, relayer, settings, running, caller, treasury, http)
        if caller_credit:
            market.fund(caller.address, caller_credit)
        yield market
    finally:
        relayer.close()
        for provider in running.values():
            provider.server.should_exit = True
        for provider in running.values():
            provider.thread.join(5)
        http.close()
