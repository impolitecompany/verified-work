"""The relayer: the off-chain middle of the provider market.

It keeps the list of registered providers, collects their signed quotes, picks the pair for a job,
runs commit, the exchange of commitments and reveal between the providers, asks the mid provider when
the two disagree and the trusted provider when the mid provider sides with neither, builds the one
settlement the contract accepts for the job, and submits settlements in batches through a
`SettlementBackend`. One request is one job: the whole ladder is in the contract. It holds no provider key and moves no money: who is paid is
decided by the contract from signatures the relayer only carries.

What the relayer is trusted for, and what it is not:
- it cannot pay a provider the caller did not name or more than the caller's maximum prices and
  budget, cannot forge an answer, and cannot make a provider's answer look different (the contract
  checks every signature);
- it can refuse to serve, and it chooses when a settlement is submitted. It cannot settle around an
  answer that is on record at the contract, and every provider can put its own evidence there.
"""

from __future__ import annotations

import json
import logging
import random
import secrets
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from fractions import Fraction
from itertools import combinations
from typing import Any
from urllib.parse import urlsplit

from vw_client import PairingPolicy
from vw_client.canonical import answer_hash, canonical, keccak256, task_class_id
from vw_client.model import Address, ProviderRecord
from vw_client.provider_protocol import (
    ROLES,
    CommitReply,
    JobRequest,
    PrepareReport,
    ProtocolError,
    ProviderClient,
    Quote,
    Registration,
    RevealReply,
    TrustedReply,
)
from vw_client.ranking import NotEnoughProviders
from vw_client.selection import score_pairs, select_pair_by_agreement, split_cost
from vw_client.settlement import (
    ZERO32,
    Domain,
    JobAuthorization,
    JobSettled,
    Outcome,
    Reason,
    Settlement,
    Signer,
    budget_for,
    charge_for,
    commit_hash,
    commitment_of,
    expected_event,
    from_hex,
    mid_hash,
    reveal_hash,
    to_hex,
    trusted_hash,
    valid_signature,
)
from vw_client.settlement_backend import (
    ChainSettlement,
    ChannelDescriptor,
    MemorySettlement,
    SettlementBackend,
    SettlementError,
    voucher_digest,
)

from .config import Settings
from .db import Connection
from .errors import ApiError
from .evidence import Checks, findings
from .logs import log
from .market_store import POSTED_BUILT, POSTED_DONE, MarketStore, ProviderRow, QueuedJob
from .safe_http import EndpointRefused, LocalEndpoints, Resolver, guarded_client, vet
from .selection_state import shared_state
from .store import Store
from .subset import Subset

# What a request's status is for each outcome. Which rung decided is reported next to it (`decided_by`).
STATUS = {
    Outcome.AGREED: "agreed", Outcome.MID_DECIDED: "resolved", Outcome.ESCALATED: "resolved",
    Outcome.UNRESOLVED: "no_answer",
}  # fmt: skip
OLD_FORMAT = "OLD_FORMAT"  # a stored settlement written for an earlier contract version: it cannot be submitted
# How long after a job's expiry a job stranded in an unconfirmed batch is checked on chain and refunded.
STRANDED_MARGIN = 600


# Of a trial's time limit (`trial_seconds`): kept back from the race for the signing and chain reads that
# follow it, and the most a job waits for a mid provider that is still working before it goes on without it.
SIGNING_SECONDS = 2.0
MID_WAIT_SECONDS = 3.0

_LOG = logging.getLogger("vw_service.relayer")

@dataclass
class _Trace:
    """What one request did, for routing studies: where its time went, which providers were asked to
    prepare and what they said it cost, and which jobs it proposed. Held by the thread that serves the
    request, so other requests at the same time are not mixed in."""

    ref: str
    custody: str
    origin: str
    task_class: str
    began: float = field(default_factory=time.monotonic)
    steps: dict[str, int] = field(default_factory=dict)
    prepares: list[tuple[Address, PrepareReport | None]] = field(default_factory=list)
    proposed: list[tuple[str, Address, Address]] = field(default_factory=list)  # job key, provider A, provider B
    receipts: list[str] = field(default_factory=list)
    # Only for a request with a time limit (a trial): when it ends on the monotonic clock, the providers
    # asked to prepare without waiting for them, what they quoted in all, and the mid and trusted ones used.
    deadline: float | None = None
    early: dict[Address, Future[PrepareReport | None]] = field(default_factory=dict)
    early_cost: int = 0
    judges: set[Address] = field(default_factory=set)
    started: bool = False  # a provider was asked to work, or a job was signed: somebody may be owed for it

    def left(self) -> float | None:
        """Seconds until the time limit, never below zero; None without one."""
        return None if self.deadline is None else max(0.0, self.deadline - time.monotonic())


_traces = threading.local()


def _trace() -> _Trace | None:
    return getattr(_traces, "current", None)


@contextmanager
def _timed(step: str) -> Iterator[None]:
    began = time.monotonic()
    try:
        yield
    finally:
        trace = _trace()
        if trace is not None:
            trace.steps[step] = trace.steps.get(step, 0) + round((time.monotonic() - began) * 1000)


@dataclass(frozen=True)
class MarketSettings:
    token: Address
    reveal_window: int = 120  # seconds from proposal to the reveal deadline
    settle_grace: int = 600  # seconds after the trusted window in which an unresolved job can still be settled
    max_fee_bps: int = 200  # what authorizations allow; must be at least the contract's fee
    # The flat per-job fee authorizations allow, in token units, when that is more than the contract takes
    # now; 0: exactly what the contract takes when the authorization is written.
    max_flat_fee: int = 0
    cross_family: bool = True  # agreement counts only between two different vendor families
    ladder: bool = True  # name a mid provider (the contract's middle rung) when one is available
    auto_approve: bool = False  # False: a registration waits for the operator
    allow_loopback_http: bool = False  # tests and local runs only
    # The operator's own providers on plain http at a loopback address (a sidecar), listed exactly
    # (VW_MARKET_LOCAL_PROVIDER_ENDPOINTS). Only these may be plain-http loopback when the setting above is off.
    local_provider_endpoints: tuple[str, ...] = ()
    registration_max_age: int = 600
    top_trusted: Address | None = None  # which trusted provider is the last rung; None: the dearest
    middle: Address | None = None  # which mid-role provider is the middle rung; None: the cheapest
    operator_callers: frozenset[Address] = frozenset()  # caller addresses that are the operator's own
    provider_timeout: float = 120.0
    # A free trial has a person watching it: it asks several low-cost providers at once, goes on with the first
    # two that have an answer, and ends after this many seconds with an answer or an error. 0: as any other job.
    trial_seconds: float = 10.0
    # How many low-cost providers a trial asks at most (`_shortlist`). Every one of them buys its answer.
    trial_fanout: int = 5
    # Quotes are collected from every approved provider before each job. One that has not quoted after this
    # many seconds is left out, so that a provider that hangs cannot hold up everybody else's jobs.
    quote_seconds: float = 3.0
    quote_cache_seconds: int = 30  # how long a provider's signed quote is reused before asking again
    flush_inline: bool = True  # submit due settlements right after each request; False: only when `flush` is called
    # A job with a mid or trusted answer that is still unsettled this long before its answer window ends
    # gets those answers put on record (postMidAnswer, postTrustedAnswer), so that it can still settle after.
    post_margin: int = 300
    # Ask the chosen low-cost providers whether they have an answer (`/v1/prepare`) before the authorization
    # that names them is written, so that a provider without one is replaced before anybody signs.
    prepare: bool = True
    # A caller that asks for proposals and never signs makes providers work for nothing. This many prepared
    # proposals per caller per hour may stay unsigned; beyond it proposals are written without asking.
    prepare_unsigned_per_hour: int = 30
    # A proposal request signed by the caller key (`JobRequest`) is accepted this many seconds either side of
    # its `issuedAt`, and once.
    request_max_age: int = 300
    release: str = ""  # the deployed release, recorded with each job and prepare row

    def __post_init__(self) -> None:
        if self.reveal_window < 10 or self.settle_grace < 60:
            raise ValueError("reveal_window must be at least 10 seconds and settle_grace at least 60")
        if self.trial_fanout < 2 or self.quote_seconds <= 0:
            raise ValueError("trial_fanout must be at least 2 and quote_seconds above zero")


@dataclass(frozen=True)
class Proposal:
    """The unsigned authorization for one request. It names the low-cost pair, the mid provider (zero
    address and zero price when the job has no middle rung) and the trusted provider."""

    task_class: str
    authorization: JobAuthorization
    quotes: tuple[Quote, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "task_class": self.task_class,
            "authorization": self.authorization.to_json(),
            "quotes": [quote.to_json() for quote in self.quotes],
        }


@dataclass
class Attempt:
    """One job run through the protocol."""

    auth: JobAuthorization
    status: str  # "settle" | "abandoned"
    settlement: Settlement | None = None
    not_before: int = 0
    settle_by: int = 0  # with a mid or trusted answer: the end of the answer window (or the expiry, if sooner)
    answer: str | None = None
    reason: str = ""
    upstream: dict[str, dict[str, str]] = field(default_factory=dict)  # provider hex -> its reported purchase
    answers: dict[str, str] = field(default_factory=dict)  # provider hex -> canonical answer it gave
    failed: tuple[Address, ...] = ()  # low-cost providers that did not commit (unreachable, or a bad reply)
    declined: tuple[Address, ...] = ()  # low-cost providers that declined to commit: they have no answer


@dataclass
class MarketResult:
    receipt_id: str
    status: str  # agreed | resolved | no_answer
    answer: str | None
    answer_hash: str | None
    task_class: str
    attempt: Attempt
    event: JobSettled | None  # what the job's settlement pays, as computed off-chain
    settlement_status: str  # settled | queued | simulated | rejected | abandoned
    charged: int
    lines: list[dict[str, Any]]
    decided_by: str = "nobody"  # low_cost | mid | trusted | nobody: the rung whose answer is the final one
    attempts: list[str] = field(default_factory=list)  # receipt ids of every attempt of the request, this one last
    asked_cost: int = 0  # a trial: what all the providers it asked early quoted, used or not
    evidence: list[dict[str, Any]] = field(default_factory=list)  # what was checked, see evidence.py


ENDPOINT_UNUSABLE = (
    "the endpoint cannot be used: it must be an https URL on a public host that answers the provider protocol "
    "as the registering provider, for this chain, contract and token"
)


def endpoint_allowed(
    endpoint: str, allow_loopback_http: bool, resolver: Resolver | None = None, local: LocalEndpoints | None = None
) -> bool:
    """A provider endpoint must be an https URL whose host resolves only to public addresses (see
    `safe_http`), or exactly one of the operator's listed local endpoints. This is the check at
    registration; the same check runs again, with the connection pinned to the checked address, on every
    request the relayer makes."""
    if local and local.registered(endpoint):
        return True
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return False
    if parts.query or parts.fragment:
        return False
    try:
        vet(endpoint, allow_loopback_http, resolver)
    except EndpointRefused:
        return False
    return True


class Relayer:
    def __init__(
        self,
        *,
        settings: Settings,
        market: MarketSettings,
        store: Store,
        market_store: MarketStore,
        backend: SettlementBackend,
        resolver: Resolver | None = None,
        transport: Any = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.settings = settings
        self.market = market
        self.store = store
        self.db = market_store
        self.backend = backend
        self.domain = Domain(backend.chain_id, backend.address)
        # Every call to a provider endpoint goes through this client and no other: each request is
        # vetted and pinned (safe_http). `resolver` and `transport` exist for tests.
        self._resolver = resolver
        self._local = LocalEndpoints(market.local_provider_endpoints)
        self._http = guarded_client(
            allow_loopback=market.allow_loopback_http, resolver=resolver, inner=transport, timeout=market.provider_timeout,
            local=self._local,
        )  # fmt: skip
        self._rng = rng or random.SystemRandom()
        self._clock = clock or backend.now
        self._lock = threading.Lock()  # selection and admission
        self._flush_lock = threading.Lock()  # one flush at a time in this process
        # Set by the app: one flush at a time across processes, while a deployment runs two copies. Two would do
        # no harm to the money (every step is taken once, from the job's status) but would build a batch twice.
        self.flush_lease: Callable[[], bool] | None = None
        self.flush_release: Callable[[], None] | None = None
        # Admitted requests whose jobs are not in the database yet: their budgets count against the
        # caller's credit, and their job keys cannot be admitted a second time. Guarded by `_lock`.
        self._admitted_budget: dict[Address, int] = {}
        self._admitted_keys: set[bytes] = set()
        self._quotes: dict[tuple[str, str], Quote] = {}
        # Set by the app when keyed jobs are billed per job: gives a rejected job's price back, in the transaction
        # that marks it rejected. Returns False for a receipt that was not billed that way.
        self.refund_hook: Callable[[Connection, str], bool] | None = None
        # Only the running service refunds jobs stranded in unconfirmed batches (`_refund_stranded`): it is the
        # one with the billing refund hook. An admin CLI relayer must not, or it would give back the wrong amount.
        self.refunds_stranded = False
        # (caller, spec hash) -> when first noted, and the low-cost providers known to have no answer for it.
        self._no_answer: dict[tuple[Address, bytes], tuple[int, set[Address]]] = {}
        self._unsigned: dict[Address, list[int]] = {}  # caller -> times of prepared proposals not yet signed
        self._requests_seen: dict[bytes, int] = {}  # digest of a signed proposal request -> its issuedAt
        self._quote_seen: dict[tuple[str, str], int] = {}
        # Quote requests still out, at most one per provider and class however many jobs ask meanwhile: one that
        # never ends holds one worker, not all of them.
        self._quote_asks: dict[tuple[str, str], Future[Quote | None]] = {}
        self._quote_asks_lock = threading.Lock()
        self._quote_missed: dict[tuple[str, str], int] = {}  # when a low-cost provider last failed to quote
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="relayer")
        self._quote_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="relayer-quote")
        # Separate, so that a slow provider nobody waits for any more never holds up another job's commit.
        self._early_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="relayer-early")
        self.policy = PairingPolicy(
            explore_bps=settings.pair_explore_bps, min_jobs=settings.pair_min_jobs, prior_weight=settings.pair_prior_weight
        )
        if backend.fee_bps() > market.max_fee_bps:
            raise ValueError("the contract's fee is above what this relayer's authorizations allow")

    def now(self) -> int:
        return int(self._clock())

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._early_pool.shutdown(wait=False, cancel_futures=True)
        self._quote_pool.shutdown(wait=False, cancel_futures=True)
        self._http.close()

    def _client(self, endpoint: str, token: str = "") -> ProviderClient:
        """`token` is the provider's own access token from its signed registration; it goes only to that
        provider's endpoint, and only through the guarded client."""
        trace = _trace()
        left = trace.left() if trace is not None else None
        timeout = self.market.provider_timeout if left is None else min(self.market.provider_timeout, max(0.1, left))
        return ProviderClient(endpoint, self._http, timeout, token)

    def provider_client(self, row: ProviderRow, timeout: float) -> ProviderClient:
        """A client for one provider with its own time limit, through the same guarded connection as every
        other call to a provider. For work outside a job (chat.py)."""
        return ProviderClient(row.endpoint, self._http, timeout, row.access_token)

    def _ask_early(self, trace: _Trace, row: ProviderRow, quote: Quote, caller: Address, prompt: str, task_class: str) -> None:
        """Has a provider start on its answer, once per request, without waiting for it."""
        if quote.provider in trace.early:
            return
        client = self._client(row.endpoint, row.access_token)

        def ask() -> PrepareReport | None:
            try:
                return client.prepare_report(caller, prompt, task_class)
            except ProtocolError:
                return None

        trace.started = True
        trace.early[quote.provider] = self._early_pool.submit(ask)
        trace.early_cost += quote.price

    # ---- registration ------------------------------------------------------------------

    def register(self, registration: Registration, kind: str = "independent") -> ProviderRow:
        """Accepts a registration signed by the provider's key. The provider at the endpoint must answer
        as that address, on this chain and contract. New providers wait for the operator's approval
        unless `auto_approve` is set, and so does an approved provider that changes its endpoint, task
        classes, roles, family, name or model: it is offered no job until approved again. The name and the
        model come from the endpoint's own `/v1/provider`."""
        now = self.now()
        if not valid_signature(registration.provider, registration.digest(self.domain), registration.signature):
            raise ApiError(400, "bad_registration_signature", "the registration is not signed by the provider's key")
        # Recent, and (in the store, below) later than the stored one: an old signed registration, replayed
        # by whoever saw it, is refused on both counts. A little ahead is allowed for a provider's clock.
        if not -self.market.registration_max_age <= now - registration.issued_at <= self.market.registration_max_age:
            raise ApiError(400, "stale_registration", "issued_at is too far from the current time")
        # One answer for every way the endpoint can fail, so that registering cannot be used to learn
        # what is reachable from this service.
        unusable = ApiError(400, "endpoint_unusable", ENDPOINT_UNUSABLE)
        if not endpoint_allowed(registration.endpoint, self.market.allow_loopback_http, self._resolver, self._local):
            raise unusable
        unknown = [c for c in registration.task_classes if c not in self.settings.task_classes]
        if unknown or not registration.task_classes:
            raise ApiError(400, "unknown_task_class", "task_classes must be among this market's classes")
        if not registration.roles or any(role not in ROLES for role in registration.roles):
            raise ApiError(400, "bad_roles", "roles must be among low_cost, mid and trusted")
        if not registration.family or len(registration.family) > 40:
            raise ApiError(400, "bad_family", "family names the model vendor, 1 to 40 characters")
        try:
            info = self._client(registration.endpoint).info()
        except ProtocolError:
            raise unusable from None
        if (info.address, info.chain_id, info.settlement, info.token) != (
            registration.provider, self.domain.chain_id, self.domain.verifying_contract, self.market.token,
        ):  # fmt: skip
            raise unusable
        name, model = info.name.strip(), info.model.strip()
        if len(name) > 40 or len(model) > 80 or not (name + model).isprintable():
            raise ApiError(400, "bad_name", "the provider's name has at most 40 characters and its model 80, all printable")
        address = to_hex(registration.provider)
        status = "approved" if self.market.auto_approve else "pending"
        stored = self.db.save_provider(
            address, registration.endpoint, registration.task_classes, registration.roles, registration.family,
            kind, status, registration.issued_at, to_hex(registration.signature), registration.access_token, name, model,
        )  # fmt: skip
        if not stored:
            raise ApiError(409, "registration_not_newer", "a registration at least as new is already stored")
        # A quote held from the endpoint as it was says nothing about the one registered now.
        for key in [key for key in self._quotes if key[0] == address]:
            del self._quotes[key]
        return next(row for row in self.db.providers() if row.address == address)

    # ---- quotes and selection ------------------------------------------------------------

    def _quote(self, row: ProviderRow, task_class: str) -> Quote | None:
        """The provider's signed quote for a class, held until shortly before it runs out."""
        key = (row.address, task_class)
        now = self.now()
        held = self._quotes.get(key)
        if held is not None and held.valid_until - now > self.market.reveal_window and now < self._quote_seen.get(key, 0) + self.market.quote_cache_seconds:
            return held
        try:
            quote = ProviderClient(row.endpoint, self._http, self.market.quote_seconds, row.access_token).quote(task_class)
        except ProtocolError:
            return None
        if (
            to_hex(quote.provider) != row.address
            or quote.task_class != task_class_id(task_class)
            or quote.token != self.market.token
            or quote.valid_until <= now
            or quote.price <= 0
            or not valid_signature(quote.provider, quote.digest(self.domain), quote.signature)
        ):
            return None
        self._quotes[key] = quote
        self._quote_seen[key] = now
        return quote

    def _ask_quote(self, row: ProviderRow, task_class: str) -> Future[Quote | None]:
        key = (row.address, task_class)
        with self._quote_asks_lock:
            out = self._quote_asks.get(key)
            if out is None or out.done():
                out = self._quote_asks[key] = self._quote_pool.submit(self._quote, row, task_class)
            return out

    def _serving(self, task_class: str) -> list[ProviderRow]:
        return [row for row in self.db.providers("approved") if task_class in row.task_classes]

    def check_subset(self, task_class: str, only: Subset | None) -> None:
        if only is not None:
            only.check(self._serving(task_class), self.market.cross_family)

    def quotes(self, task_class: str, only: Subset | None = None) -> dict[str, tuple[ProviderRow, Quote]]:
        """Current bids for a class. With `only`, nobody outside the buyer's limits is asked."""
        rows = self._serving(task_class)
        if only is not None:
            rows = only.allowed(rows)
        with _timed("quotes"):
            now = self.now()
            # A low-cost provider that failed to quote is not asked again for a while: there are others. The
            # upper rungs have no stand-in, so they are asked every time.
            asked = {
                row.address: (row, self._ask_quote(row, task_class))
                for row in rows
                if set(row.roles) != {"low_cost"}
                or now >= self._quote_missed.get((row.address, task_class), -self.market.quote_cache_seconds) + self.market.quote_cache_seconds
            }
            # The wait is bounded here and not only by the HTTP timeout, which a reply sent byte by byte outlasts.
            wait([future for _, future in asked.values()], timeout=self.market.quote_seconds)
            found: dict[str, tuple[ProviderRow, Quote]] = {}
            for address, (row, future) in asked.items():
                quote = future.result() if future.done() else None
                if quote is None:
                    if future.done() or future.running():  # one still waiting for a worker did nothing wrong
                        self._quote_missed[address, task_class] = now
                else:
                    self._quote_missed.pop((address, task_class), None)
                    found[address] = (row, quote)
        return found

    def _rungs(self, quotes: Mapping[str, tuple[ProviderRow, Quote]]) -> tuple[Quote | None, Quote]:
        """(mid rung or None, last rung). The last rung is a trusted-role provider on the contract's
        trusted allowlist; the mid rung a mid-role provider on its mid allowlist (a separate list) that
        asks less than the last rung, else there is no point in asking it first."""
        trusted = [
            quote
            for row, quote in quotes.values()
            if "trusted" in row.roles and self.backend.is_trusted_provider(quote.provider)
        ]
        if not trusted:
            raise ApiError(503, "no_trusted_provider", "no trusted provider is available for this task class")
        top = next((q for q in trusted if q.provider == self.market.top_trusted), None) or max(
            trusted, key=lambda q: (q.price, q.provider)
        )
        middle = None
        if self.market.ladder:
            others = [
                quote
                for row, quote in quotes.values()
                if "mid" in row.roles
                and quote.provider != top.provider
                and quote.price < top.price
                and self.backend.is_mid_provider(quote.provider)
            ]
            if others:
                middle = next((q for q in others if q.provider == self.market.middle), None) or min(
                    others, key=lambda q: (q.price, q.provider)
                )
        return middle, top

    def next_nonce(self, caller: Address) -> int:
        """The next job nonce for a caller: consecutive numbers (see `MarketStore.next_nonce` for why),
        starting, for a caller this database has not served, at a number made from the current time, so
        that a new database never walks over the nonces an older one used."""
        with _timed("nonce"):
            return self._next_nonce(caller)

    def _next_nonce(self, caller: Address) -> int:
        for _ in range(64):
            nonce = self.db.next_nonce(to_hex(caller), self.now() << 16)
            if not self.backend.is_nonce_used(caller, nonce):
                return nonce
        raise ApiError(503, "no_nonce", "no unused nonce was found for this caller")

    def propose(
        self, caller: Address, prompt: str, task_class: str, budget: int, nonce: int | None = None,
        exclude: Collection[Address] = (), prepare: bool = True, only: Subset | None = None,
        pair_cap: int | None = None, prior: tuple[bytes, ...] | None = None,
    ) -> Proposal:  # fmt: skip
        """Picks the pair and writes the authorization the caller is to sign. `nonce=None`: the relayer
        takes the caller's next consecutive nonce. With `prepare`, the pair is first asked whether it has
        an answer (the providers run their models now; nothing but yes or no comes back), and a provider
        without one is replaced, so that the authorization names providers that can commit. Nothing is
        reserved or charged. `pair_cap`: the most the pair may come to with its fee, whatever the budget has
        room for, on a job somebody else than the buyer pays for."""
        if task_class not in self.settings.task_classes:
            raise ApiError(400, "unknown_task_class", "that task class is not served")
        self.check_subset(task_class, only)
        fee_bps, flat_fee = self.backend.fee_bps(), self.backend.flat_fee()
        quotes = self.quotes(task_class, only)
        middle, top = self._rungs(quotes)
        outside = {top.provider} | ({middle.provider} if middle else set())
        class_id = task_class_id(task_class)
        candidates = {
            address: (row, quote)
            for address, (row, quote) in quotes.items()
            if "low_cost" in row.roles and quote.provider not in outside and quote.provider not in (caller, *exclude)
        }
        # What the rungs above the pair can cost: the budget must leave room for both.
        above = [top.price, *([middle.price] if middle else [])]
        reserved = budget_for(above, fee_bps, flat_fee)  # the flat per-job fee is reserved here, once
        room = budget - reserved if pair_cap is None else min(budget - reserved, pair_cap)

        def all_in_price(quote: Quote) -> int:
            return charge_for(quote.price, fee_bps)

        on_split = split_cost(all_in_price(middle) if middle else None, all_in_price(top), self._mid_settles(task_class))

        def pick(without: Collection[Address], keep: Collection[Address] = ()) -> tuple[ProviderRecord, ProviderRecord]:
            low_cost = {address: entry for address, entry in candidates.items() if entry[1].provider not in without}
            names = {address: quote.provider for address, (_, quote) in low_cost.items()}
            with self._lock:
                history, reputation = shared_state(self.store, self.settings, task_class, class_id, names)
                records = [
                    ProviderRecord(quote.provider, class_id, *reputation.get(quote.provider, (0, 0)), quote.price)
                    for _, quote in low_cost.values()
                ]
                return select_pair_by_agreement(
                    records, history, class_id, budget, self._rng, fee_bps,
                    trusted_cost=on_split, max_total_cost=room,
                    policy=self.policy,
                    families={q.provider: row.family for row, q in low_cost.values()} if self.market.cross_family else None,
                    operators={q.provider: row.operator for row, q in low_cost.values() if row.operator},
                    require=keep, prior=prior,
                )  # fmt: skip

        def is_ready(provider: Address) -> PrepareReport | None:
            """Whether the provider has an answer, with what it says that cost; None when it would not or
            could not say."""
            row = candidates[to_hex(provider)][0]
            try:
                return self._client(row.endpoint, row.access_token).prepare_report(caller, prompt, task_class)
            except ProtocolError:
                return None

        # Providers known to have no answer for this prompt are passed over. Only when no pair is left
        # without them is one taken all the same: it is then asked for a commitment it will never open
        # (`blank_ok`), which is how a job with a single answering provider still reaches the upper rungs.
        topic = (caller, keccak256(prompt.encode("utf-8")))
        asked: set[Address] = set()
        ready: set[Address] = set()  # said yes: its answer is bought, so it stays in the pair if it can
        pair: tuple[ProviderRecord, ProviderRecord] | None = None
        racing = _trace()
        not_raced: set[Address] = set()
        if racing is not None and racing.deadline is not None and prepare and self.market.prepare:
            with _timed("prepare"):
                raced = self._shortlist(candidates, self._without_answer(topic))
                pair, ready = self._race(racing, raced, quotes, middle, pick, topic, prompt, task_class)
            asked = {quote.provider for _, quote in raced.values()}
            # A trial never goes on to buy answers beyond those it raced, whatever they came to.
            not_raced = {quote.provider for _, quote in candidates.values()} - asked
        for _ in range(8 if pair is None else 0):
            without = self._without_answer(topic)
            tries: list[tuple[set[Address], set[Address]]] = [(without, ready), (without, set())] if ready else [(without, set())]
            tries += [(without - {address}, set()) for address in sorted(without)] + [(set(), set())]
            pair = None
            for left_out, keep in tries:
                try:
                    pair = pick(left_out | not_raced, keep)
                    break
                except NotEnoughProviders:
                    continue
            if pair is None or not (prepare and self.market.prepare):
                break
            unknown = [record.address for record in pair if record.address not in asked]
            asked.update(unknown)
            trace = _trace()
            if trace is not None:
                trace.started = True
            with _timed("prepare"):
                reports = dict(zip(unknown, self._pool.map(is_ready, unknown), strict=True))
            if trace is not None:
                trace.prepares.extend(reports.items())
            answers = {address: None if report is None else report.ready for address, report in reports.items()}
            ready.update(address for address, answer in answers.items() if answer is True)
            empty = [address for address, answer in answers.items() if answer is False]
            if not empty:
                break
            self._note_no_answer(topic, empty)
        if pair is None:
            raise ApiError(503, "no_provider_pair", "no pair of low-cost providers fits the budget for this task class")
        first, second = pair
        now = self.now()
        reveal_deadline = now + self.market.reveal_window
        expiry = reveal_deadline + self.backend.trusted_window() + self.market.settle_grace
        # The budget covers A, B, the mid and the trusted provider, each with the caller's half of the fee.
        # (No job pays all four: when A and B differ at most one of them matches the final answer.)
        worst = budget_for([first.price, second.price, *above], fee_bps, flat_fee)
        authorization = JobAuthorization(
            caller=caller, nonce=self.next_nonce(caller) if nonce is None else nonce, token=self.market.token,
            provider_a=first.address, provider_b=second.address,
            mid_provider=middle.provider if middle else bytes(20), trusted_provider=top.provider,
            task_class=class_id, spec_hash=keccak256(prompt.encode("utf-8")), max_price_a=first.price,
            max_price_b=second.price, max_price_mid=middle.price if middle else 0, max_price_trusted=top.price,
            max_fee_bps=self.market.max_fee_bps,
            # Exactly the contract's flat fee now, unless the operator allows for a rise (`max_flat_fee`).
            max_flat_fee=max(flat_fee, self.market.max_flat_fee), budget=min(budget, worst), reveal_deadline=reveal_deadline,
            expiry=expiry,
        )  # fmt: skip
        rungs = [judge for judge in (middle, top) if judge is not None]
        used = [quotes[to_hex(address)][1] for address in (first.address, second.address, *(j.provider for j in rungs))]
        trace = _trace()
        if trace is not None:
            trace.proposed.append((to_hex(authorization.job_key()), first.address, second.address))
            self._log_pair_scores(trace, candidates, class_id, task_class, budget - reserved, middle, top, (first, second))
        return Proposal(task_class, authorization, tuple(used))

    def _mid_settles(self, task_class: str) -> Fraction:
        """The share of split pairs the mid rung settles in a class, one half until there is something to go by."""
        by_mid, by_top = self.db.split_deciders(task_class)
        return Fraction(by_mid + 1, by_mid + by_top + 2)

    def _shortlist(
        self, candidates: Mapping[str, tuple[ProviderRow, Quote]], without: Collection[Address]
    ) -> dict[str, tuple[ProviderRow, Quote]]:
        """The low-cost providers a trial asks, at most `trial_fanout`. Asking is what costs money, so all but
        one place go to the lowest bids, one per vendor and operator before a second of any, because a pair needs
        two of each. The last place goes to one of the others at random, so that every approved provider gets
        asked in the end, whatever it bids."""
        usable = {a: entry for a, entry in candidates.items() if entry[1].provider not in without}
        if len(usable) < 2:
            usable = dict(candidates)
        if len(usable) <= self.market.trial_fanout:
            return usable
        # In rounds: each takes the lowest bids that share no vendor and no operator with one already in it.
        left, ranked = sorted(usable, key=lambda address: (usable[address][1].price, address)), []
        while left:
            taken: list[str] = []
            for address in left:
                if all(usable[address][0].may_pair(usable[other][0], True) for other in taken):
                    taken.append(address)
            ranked += taken
            left = [address for address in left if address not in taken]
        chosen = ranked[: self.market.trial_fanout - 1]
        chosen.append(self._rng.choice(ranked[self.market.trial_fanout - 1 :]))
        return {address: usable[address] for address in chosen}

    def _race(
        self, trace: _Trace, candidates: Mapping[str, tuple[ProviderRow, Quote]], quotes: Mapping[str, tuple[ProviderRow, Quote]],
        middle: Quote | None, pick: Callable[[Collection[Address]], tuple[ProviderRecord, ProviderRecord]],
        topic: tuple[Address, bytes], prompt: str, task_class: str,
    ) -> tuple[tuple[ProviderRecord, ProviderRecord] | None, set[Address]]:  # fmt: skip
        """Asks every one of `candidates` at once and takes the first pair that can be made of those with an
        answer. The mid provider starts too, so that a split pair does not wait for it. Returns the pair, or
        None when everybody has replied and no pair can be made, and the providers that have an answer."""
        for row, quote in candidates.values():
            self._ask_early(trace, row, quote, topic[0], prompt, task_class)
        if middle is not None:
            self._ask_early(trace, quotes[to_hex(middle.provider)][0], middle, topic[0], prompt, task_class)
        everyone = {quote.provider for _, quote in candidates.values()}
        others = {quote.provider for _, quote in quotes.values()} - everyone  # quoted, but not asked here
        while True:
            waiting = {trace.early[address] for address in everyone if not trace.early[address].done()}
            replies = {a: trace.early[a].result() for a in everyone if trace.early[a] not in waiting}
            ready = {address for address, report in replies.items() if report is not None and report.ready}
            self._note_no_answer(topic, [a for a, report in replies.items() if report is not None and not report.ready])
            if len(ready) >= 2:
                try:
                    return pick((everyone | others) - ready), ready
                except NotEnoughProviders:
                    pass  # of one vendor or operator, or too dear together: wait for another
            if not waiting:
                return None, ready
            left = (trace.left() or 0.0) - SIGNING_SECONDS
            if left <= 0:
                raise ApiError(504, "trial_too_slow", "the models took too long over this task; try again or try a shorter one")
            wait(waiting, timeout=left, return_when=FIRST_COMPLETED)

    def _log_pair_scores(
        self, trace: _Trace, candidates: Mapping[str, tuple[ProviderRow, Quote]], class_id: bytes, task_class: str,
        max_total: int, middle: Quote | None, top: Quote, chosen: tuple[ProviderRecord, ProviderRecord],
    ) -> None:  # fmt: skip
        """Every pair the selector could have taken, scored as it ranks them and through the whole ladder,
        next to the pair it took. Telemetry only: nothing here changes the choice."""
        try:
            fee_bps = self.backend.fee_bps()
            names = {address: quote.provider for address, (_, quote) in candidates.items()}
            with self._lock:
                history, reputation = shared_state(self.store, self.settings, task_class, class_id, names)
            records = [ProviderRecord(q.provider, class_id, *reputation.get(q.provider, (0, 0)), q.price) for _, q in candidates.values()]
            by_mid, by_top = self.db.split_deciders(task_class)
            rows = score_pairs(
                records, history, class_id, fee_bps, mid_cost=charge_for(middle.price, fee_bps) if middle else None,
                top_cost=charge_for(top.price, fee_bps), mid_settles=self._mid_settles(task_class),
                policy=self.policy, max_total_cost=max_total,
                families={q.provider: row.family for row, q in candidates.values()} if self.market.cross_family else None,
                operators={q.provider: row.operator for row, q in candidates.values() if row.operator},
            )  # fmt: skip
            log(
                _LOG, "pair_scores", request_ref=trace.ref, task_class=task_class, release=self.market.release,
                chosen=json.dumps(sorted(to_hex(r.address) for r in chosen)), split_mid=by_mid, split_top=by_top,
                candidates=json.dumps(rows, separators=(",", ":")),
            )  # fmt: skip
        except Exception:  # noqa: BLE001 - telemetry must never fail a request
            _LOG.exception("pair_scores failed")

    # ---- admission -----------------------------------------------------------------------

    def admit(self, prompt: str, task_class: str, auth: JobAuthorization, signature: bytes) -> dict[str, ProviderRow]:
        """Checks a signed authorization before any provider works: the parties are approved providers
        in the right roles and on the contract's allowlists, the signature is the caller's, and the
        caller's credit at the contract covers the budgets of all its open jobs and is locked until
        this job expires.

        The budget is counted against the caller from here on, in the same locked step that checks it,
        so requests arriving together cannot each be admitted against the same credit; and a job key
        being worked on, or already recorded, is refused. `_release` ends the count once the job is in
        the database (where `open_budget` finds it) or the request failed."""
        rows = {row.address: row for row in self.db.providers("approved")}
        now = self.now()
        class_id = task_class_id(task_class)
        parties = [auth.provider_a, auth.provider_b, auth.trusted_provider, *([auth.mid_provider] if auth.has_mid else [])]
        if any(to_hex(p) not in rows for p in parties):
            raise ApiError(400, "unknown_provider", "the authorization names a provider that is not approved")
        if any("low_cost" not in rows[to_hex(p)].roles or task_class not in rows[to_hex(p)].task_classes for p in parties[:2]):
            raise ApiError(400, "wrong_role", "provider A and B must be low-cost providers of this task class")
        if "trusted" not in rows[to_hex(auth.trusted_provider)].roles or not self.backend.is_trusted_provider(auth.trusted_provider):
            raise ApiError(400, "wrong_role", "the trusted provider is not on the contract's allowlist")
        if auth.has_mid:
            if "mid" not in rows[to_hex(auth.mid_provider)].roles or not self.backend.is_mid_provider(auth.mid_provider):
                raise ApiError(400, "wrong_role", "the mid provider is not on the contract's mid allowlist")
            if auth.max_price_mid <= 0:
                raise ApiError(400, "bad_authorization", "a job that names a mid provider must allow it a price")
        elif auth.max_price_mid:
            raise ApiError(400, "bad_authorization", "the authorization prices a mid provider it does not name")
        if auth.token != self.market.token:
            raise ApiError(400, "bad_authorization", "the authorization is for another token")
        if len({auth.caller, *parties}) != len(parties) + 1:
            raise ApiError(400, "bad_authorization", "caller and providers must be distinct addresses")
        if auth.spec_hash != keccak256(prompt.encode("utf-8")) or auth.task_class != class_id:
            raise ApiError(400, "bad_authorization", "the authorization is for another prompt or task class")
        if auth.max_fee_bps < self.backend.fee_bps():
            raise ApiError(400, "fee_above_max", "the authorization allows a lower fee than the contract takes")
        if auth.max_flat_fee < self.backend.flat_fee():
            raise ApiError(
                400, "flat_fee_above_max", "the authorization allows a lower flat fee than the contract takes",
                flat_fee=self.backend.flat_fee(),
            )  # fmt: skip
        if auth.reveal_deadline - now < 10 or auth.expiry - auth.reveal_deadline < self.backend.trusted_window() + 60:
            raise ApiError(400, "too_late", "the authorization leaves too little time")
        if self.backend.is_nonce_used(auth.caller, auth.nonce):
            raise ApiError(409, "nonce_used", "that nonce is already used")
        if not valid_signature(auth.caller, self.domain.digest(auth.job_key()), signature):
            raise ApiError(400, "bad_caller_signature", "the authorization is not signed by its caller")
        key = auth.job_key()
        with self._lock:
            if key in self._admitted_keys or self.db.has_job(to_hex(key)):
                raise ApiError(409, "job_known", "the authorization is for a job this service already has")
            credit = self.backend.credit_of(self.market.token, auth.caller)
            open_budget = self.db.open_budget(to_hex(auth.caller)) + self._admitted_budget.get(auth.caller, 0)
            if credit < open_budget + auth.budget:
                raise ApiError(
                    402, "insufficient_credit", "the caller's credit at the settlement contract does not cover its open jobs",
                    required=open_budget + auth.budget, available=credit,
                )  # fmt: skip
            if self.backend.locked_until(self.market.token, auth.caller) < auth.expiry:
                raise ApiError(402, "credit_not_locked", "the caller's credit must be locked until the job expires", until=auth.expiry)
            self._admitted_budget[auth.caller] = self._admitted_budget.get(auth.caller, 0) + auth.budget
            self._admitted_keys.add(key)
            if self._unsigned.get(auth.caller):
                self._unsigned[auth.caller].pop(0)  # a proposal came back signed
        return rows

    def check_backing(self, caller: Address, budget: int) -> None:
        """Raises when `caller`, an account this service holds, could not have a job of `budget` admitted now. Run
        before any provider is asked to work, whose answer would then be paid for and thrown away. `admit` decides."""
        expiry = self.now() + self.market.reveal_window + self.backend.trusted_window() + self.market.settle_grace
        with self._lock:
            held = self.db.open_budget(to_hex(caller)) + self._admitted_budget.get(caller, 0)
        covered = self.backend.credit_of(self.market.token, caller) >= held + budget
        if not covered or self.backend.locked_until(self.market.token, caller) < expiry:
            log(_LOG, "custodial_backing_short", budget=budget, held=held, covered=covered)
            # Not the customer's credit: a 402 would tell them to add some.
            raise ApiError(503, "market_funds_short", "the service cannot fund this job at the moment; send the same request again later", retry_after=60)

    def _without_answer(self, topic: tuple[Address, bytes]) -> set[Address]:
        with self._lock:
            noted = self._no_answer.get(topic)
            return set(noted[1]) if noted is not None and self.now() - noted[0] < 3600 else set()

    def _note_no_answer(self, topic: tuple[Address, bytes], providers: Collection[Address]) -> None:
        now = self.now()
        with self._lock:
            if len(self._no_answer) > 20_000:
                self._no_answer = {key: value for key, value in self._no_answer.items() if now - value[0] < 3600}
            noted = self._no_answer.get(topic)
            if noted is None or now - noted[0] >= 3600:
                noted = self._no_answer[topic] = (now, set())
            noted[1].update(providers)

    def prove_request(self, request: JobRequest, signature: bytes) -> None:
        """Checks that the holder of the caller key is the one asking for a proposal: a `JobRequest` for
        this prompt and task class, signed by the caller, issued within `request_max_age` of now, and not
        seen before. Raises otherwise. Seen requests are remembered in this process until they are too old
        to be accepted, so one signature buys one proposal."""
        now, max_age = self.now(), self.market.request_max_age
        if not -max_age <= now - request.issued_at <= max_age:
            raise ApiError(400, "stale_request", "the request's issued_at is too far from the current time", now=now)
        digest = request.digest(self.domain)
        if not valid_signature(request.caller, digest, signature):
            raise ApiError(401, "bad_request_signature", "the request is not signed by the caller key")
        with self._lock:
            for seen in [d for d, issued in self._requests_seen.items() if now - issued > max_age]:
                del self._requests_seen[seen]
            if digest in self._requests_seen:
                raise ApiError(409, "request_replayed", "this signed request was already used; sign a new one")
            self._requests_seen[digest] = request.issued_at

    def may_prepare(self, caller: Address, task_class: str, only: Subset | None = None) -> bool:
        """Whether providers are asked to work on an unsigned proposal for this caller: only for a caller
        whose credit at the contract is locked and covers a job, and only while it has not left too many
        prepared proposals unsigned. This is a bound on cost, not a proof of who is asking: the caller of
        `POST /v1/jobs` must have passed `prove_request` first."""
        if not self.market.prepare:
            return False
        now = self.now()
        try:
            funded = (
                self.backend.locked_until(self.market.token, caller) > now
                and self.backend.credit_of(self.market.token, caller) >= self.worst_case(task_class, only)
            )
        except (SettlementError, ApiError):
            return False
        if not funded:
            return False
        with self._lock:
            recent = [t for t in self._unsigned.get(caller, []) if now - t < 3600]
            if len(recent) >= self.market.prepare_unsigned_per_hour:
                self._unsigned[caller] = recent
                return False
            self._unsigned[caller] = [*recent, now]
        return True

    def _expected(self, settlement: Settlement) -> JobSettled:
        """What the contract will do with a settlement, at its fees as they are now."""
        return expected_event(settlement, self.backend.fee_bps(), self.backend.flat_fee())

    def deposit_limits(self, account: Address | None = None) -> dict[str, Any]:
        """The contract's caps on money coming in (zero: none), and how much more `account` could have
        credited now. A voucher that would take the account or the token's total above a cap is refused
        whole by the contract, so a caller sizes its voucher under `room`."""
        token = self.market.token
        per_account, per_token = self.backend.max_credit_per_account(), self.backend.max_total_per_token()
        total = self.backend.total_credit(token)
        limits: dict[str, Any] = {
            "max_credit_per_account": per_account or None, "max_total_per_token": per_token or None, "total_credit": total,
        }  # fmt: skip
        rooms = [per_token - total] if per_token else []
        if account is not None:
            credit = self.backend.credit_of(token, account)
            limits["credit"] = credit
            if per_account:
                rooms.append(per_account - credit)
        limits["room"] = max(0, min(rooms)) if rooms else None
        return limits

    def _release(self, auth: JobAuthorization) -> None:
        with self._lock:
            left = self._admitted_budget.get(auth.caller, 0) - auth.budget
            if left > 0:
                self._admitted_budget[auth.caller] = left
            else:
                self._admitted_budget.pop(auth.caller, None)
            self._admitted_keys.discard(auth.job_key())

    # ---- one job through the protocol ----------------------------------------------------

    def _attempt(
        self, rows: Mapping[str, ProviderRow], auth: JobAuthorization, signature: bytes, prompt: str, task_class: str
    ) -> Attempt:
        """The ladder, one job: A and B; if they do not agree, the mid provider (when the job names one);
        if its answer equals no revealed answer, the trusted provider. Every answer obtained is carried
        in the one settlement, and the contract works out who decided and who is paid."""
        job_key = auth.job_key()
        digest = self.domain.digest
        sides = {"a": auth.provider_a, "b": auth.provider_b}
        clients = {
            side: self._client(rows[to_hex(address)].endpoint, rows[to_hex(address)].access_token)
            for side, address in sides.items()
        }
        attempt = Attempt(auth, "abandoned")

        topic = (auth.caller, auth.spec_hash)
        blank_ok = self._without_answer(topic)  # picked although known to have no answer: no other pair
        declined: list[Address] = []

        def commit(side: str) -> CommitReply | None:
            try:
                reply = clients[side].commit(auth, signature, prompt, task_class, blank_ok=sides[side] in blank_ok)
            except ProtocolError as error:
                if error.code == "no_answer":
                    declined.append(sides[side])
                return None
            limit = auth.max_price_a if side == "a" else auth.max_price_b
            struct = commit_hash(job_key, sides[side], reply.price, reply.commitment)
            ok = (
                reply.job_key == job_key
                and reply.commitment != ZERO32
                and 0 < reply.price <= limit
                and valid_signature(sides[side], digest(struct), reply.signature)
            )
            return reply if ok else None

        with _timed("commit"):
            commit_a, commit_b = self._pool.map(commit, ("a", "b"))
        for side, reply in (("a", commit_a), ("b", commit_b)):
            if reply is not None and reply.upstream:
                attempt.upstream[to_hex(sides[side])] = dict(reply.upstream)
        if commit_a is None or commit_b is None:
            # The contract needs both commitments: without them the job cannot be settled at all.
            # A provider with no answer declines; it is passed over when the request is proposed again.
            self._note_no_answer(topic, declined)
            attempt.declined = tuple(declined)
            attempt.reason = "a low-cost provider has no answer" if declined else "a low-cost provider did not commit"
            attempt.failed = tuple(
                sides[side] for side, reply in (("a", commit_a), ("b", commit_b)) if reply is None and sides[side] not in declined
            )
            return attempt
        commits = {"a": commit_a, "b": commit_b}

        def reveal(side: str) -> RevealReply | None:
            other = "b" if side == "a" else "a"
            try:
                reply = clients[side].reveal(job_key, commits[other])
            except ProtocolError:
                return None
            struct = reveal_hash(job_key, sides[side], reply.price, reply.answer_hash, reply.salt, commits[other].commitment)
            ok = (
                reply.price == commits[side].price
                and bool(canonical(reply.answer))
                and reply.answer_hash == answer_hash(reply.answer)
                and commitment_of(job_key, sides[side], reply.answer_hash, reply.salt) == commits[side].commitment
                and valid_signature(sides[side], digest(struct), reply.signature)
            )
            return reply if ok else None

        with _timed("reveal"):
            reveal_a, reveal_b = self._pool.map(reveal, ("a", "b"))
        reveals = {"a": reveal_a, "b": reveal_b}
        fields: dict[str, Any] = {"caller_sig": signature}
        for side in ("a", "b"):
            shown = reveals[side]
            fields[f"price_{side}"] = commits[side].price
            if shown is None:
                fields[f"commitment_{side}"] = commits[side].commitment
                fields[f"sig_{side}"] = commits[side].signature
            else:
                fields[f"answer_hash_{side}"] = shown.answer_hash
                fields[f"salt_{side}"] = shown.salt
                fields[f"sig_{side}"] = shown.signature
                attempt.answers[to_hex(sides[side])] = canonical(shown.answer).decode("utf-8")
        both = reveal_a is not None and reveal_b is not None
        attempt.status = "settle"
        if reveal_a is not None and reveal_b is not None and reveal_a.answer_hash == reveal_b.answer_hash:
            attempt.settlement = Settlement(auth, **fields)
            attempt.answer = attempt.answers[to_hex(auth.provider_a)]
            return attempt

        def ask(role: str) -> TrustedReply | None:
            """The mid or the trusted provider's answer over both signed commitments, checked as the
            contract will check it; None when it gave none that the contract would accept."""
            provider, limit = (
                (auth.mid_provider, auth.max_price_mid) if role == "mid" else (auth.trusted_provider, auth.max_price_trusted)
            )
            if limited is not None:
                limited.judges.add(provider)
            row = rows[to_hex(provider)]
            client = self._client(row.endpoint, row.access_token)
            try:
                call = client.mid if role == "mid" else client.trusted
                reply = call(auth, signature, prompt, task_class, commit_a, commit_b)
            except ProtocolError:
                return None
            build = mid_hash if role == "mid" else trusted_hash
            struct = build(job_key, reply.price, commit_a.commitment, commit_b.commitment, reply.answer_hash)
            ok = (
                0 < reply.price <= limit
                and bool(canonical(reply.answer))
                and reply.answer_hash == answer_hash(reply.answer)
                and valid_signature(provider, digest(struct), reply.signature)
            )
            if not ok:
                return None
            attempt.answers[to_hex(provider)] = canonical(reply.answer).decode("utf-8")
            if reply.upstream:
                attempt.upstream[to_hex(provider)] = dict(reply.upstream)
            return reply

        # From revealDeadline + trustedWindow on, the contract takes a mid or trusted answer only if it was
        # posted on-chain before then: the job must be settled, or its answers posted, by that time.
        window_end = min(auth.reveal_deadline + self.backend.trusted_window(), auth.expiry)
        trace = _trace()
        limited = trace if trace is not None and trace.deadline is not None else None

        def in_time(provider: Address, most: float) -> bool:
            """With a time limit: whether to ask this provider now. One already working is waited for, up to
            `most` seconds (asking again would buy a second answer), and passed over if it has none by then."""
            if limited is None or provider not in limited.early:
                return True
            working = limited.early[provider]
            wait([working], timeout=min(most, limited.left() or 0.0))
            if not working.done():
                return False
            report = working.result()
            return report is None or report.ready

        if limited is not None and auth.has_mid and not (auth.mid_provider in limited.early and in_time(auth.mid_provider, 0)):
            # The mid provider is late or has nothing: the last rung starts now rather than after it.
            row = rows[to_hex(auth.trusted_provider)]
            last = self._quote(row, task_class)
            if last is not None:
                self._ask_early(limited, row, last, auth.caller, prompt, task_class)
        revealed = {r.answer_hash for r in (reveal_a, reveal_b) if r is not None}
        with _timed("mid"):
            middle = ask("mid") if auth.has_mid and in_time(auth.mid_provider, MID_WAIT_SECONDS) else None
        if middle is not None:
            fields |= {"price_mid": middle.price, "mid_hash": middle.answer_hash, "mid_sig": middle.signature}
            attempt.settle_by = window_end
        if middle is not None and middle.answer_hash in revealed:
            # The mid provider sided with a low-cost answer: the contract settles this as MidDecided and
            # the trusted provider is never asked.
            attempt.settlement = Settlement(auth, **fields)
            attempt.not_before = 0 if both else auth.reveal_deadline
            attempt.answer = attempt.answers[to_hex(auth.mid_provider)]
            return attempt
        with _timed("trusted"):
            top = ask("trusted") if in_time(auth.trusted_provider, float("inf")) else None
        if top is None:
            # Unresolved, which the contract accepts only once the window is over, and then only with the
            # answers that are on record: a mid answer carried here is posted before that (see `watch`).
            attempt.settlement = Settlement(auth, **fields)
            attempt.not_before = auth.reveal_deadline + self.backend.trusted_window()
            attempt.reason = "no trusted answer"
            return attempt
        fields |= {"price_trusted": top.price, "trusted_hash": top.answer_hash, "trusted_sig": top.signature}
        attempt.settlement = Settlement(auth, **fields)
        attempt.not_before = 0 if both else auth.reveal_deadline
        attempt.settle_by = window_end
        attempt.answer = attempt.answers[to_hex(auth.trusted_provider)]
        return attempt

    def run(
        self,
        prompt: str,
        task_class: str,
        auth: JobAuthorization,
        signature: bytes,
        *,
        origin: str,
        custody: str,
        key_id: int | None = None,
        channel_id: str | None = None,
        key_debited: bool = True,
    ) -> MarketResult:
        """Runs a request: one signed authorization, one job, one settlement."""
        with _timed("admit"):
            rows = self.admit(prompt, task_class, auth, signature)
        try:
            return self._run(rows, prompt, task_class, auth, signature, origin, custody, key_id, channel_id, key_debited)
        finally:
            self._release(auth)

    def _run(
        self, rows: Mapping[str, ProviderRow], prompt: str, task_class: str, auth: JobAuthorization,
        signature: bytes, origin: str, custody: str, key_id: int | None, channel_id: str | None,
        key_debited: bool,
    ) -> MarketResult:  # fmt: skip
        receipt_id = "rcpt_" + secrets.token_urlsafe(16)
        trace = _trace()
        if trace is not None:
            trace.receipts.append(receipt_id)
        attempt = self._attempt(rows, auth, signature, prompt, task_class)
        event = self._expected(attempt.settlement) if attempt.settlement is not None else None
        job_key = to_hex(auth.job_key())
        self.db.add_job(
            job_key=job_key, receipt_id=receipt_id, origin=origin, custody=custody, key_id=key_id,
            caller=to_hex(auth.caller), task_class=task_class, provider_a=to_hex(auth.provider_a),
            provider_b=to_hex(auth.provider_b), mid=to_hex(auth.mid_provider) if auth.has_mid else "",
            trusted=to_hex(auth.trusted_provider),
            status="queued" if attempt.status == "settle" else attempt.status, budget=auth.budget,
            expiry=auth.expiry, outcome=STATUS[event.outcome] if event else None,
            decided_by=event.decided_by if event else None,
            agreed=bool(event and event.outcome is Outcome.AGREED),
            paid=(event.paid_a, event.paid_b, event.paid_mid, event.paid_trusted) if event else (0, 0, 0, 0),
            fee=event.fee if event else 0, not_before=attempt.not_before,
            settlement=attempt.settlement.to_json() if attempt.settlement else None, channel_id=channel_id,
            reason=attempt.reason or None, settle_by=attempt.settle_by, release=self.market.release,
            request_ref=trace.ref if trace is not None else "", key_debited=key_debited,
        )  # fmt: skip
        for provider, details in attempt.upstream.items():
            try:
                amount = int(details.get("amount", "0"))
            except ValueError:
                amount = 0
            self.db.add_upstream(
                job_key, provider, origin, service=details.get("service", ""), intent=details.get("intent", ""),
                amount=max(0, amount), currency=details.get("currency", ""), reference=details.get("reference", ""),
                confirmed=details.get("confirmed") == "true",
            )  # fmt: skip
        status = STATUS[event.outcome] if event is not None else "no_answer"
        return MarketResult(
            receipt_id=receipt_id, status=status, answer=attempt.answer if status != "no_answer" else None,
            answer_hash=to_hex(event.final_hash) if event is not None and status != "no_answer" else None,
            task_class=task_class, attempt=attempt, event=event,
            settlement_status="queued" if attempt.status == "settle" else attempt.status,
            charged=event.charged if event is not None else 0, lines=self._lines(attempt, event),
            decided_by=event.decided_by if event is not None else "nobody",
        )  # fmt: skip

    def _lines(self, attempt: Attempt, event: JobSettled | None) -> list[dict[str, Any]]:
        """One line per provider that took part: role, whether it answered, whether it matched, what it is paid."""
        auth = attempt.auth
        roles: dict[str, str] = {to_hex(auth.provider_a): "low_cost", to_hex(auth.provider_b): "low_cost"}
        for provider, role in ((auth.mid_provider, "mid"), (auth.trusted_provider, "trusted")):
            address = to_hex(provider)
            if address in attempt.answers or attempt.upstream.get(address):
                roles[address] = role
        lines = []
        for address, role in roles.items():
            text = attempt.answers.get(address)
            lines.append(
                {
                    "provider": address, "role": role, "answered": text is not None, "canonical_answer": text,
                    "matched_final": bool(event and text is not None and answer_hash(text) == event.final_hash),
                    "paid": event.paid(from_hex(address, 20)) if event is not None else 0,
                    "upstream": attempt.upstream.get(address),
                }
            )  # fmt: skip
        return lines

    # ---- the two ways a request arrives ----------------------------------------------------

    def worst_case(self, task_class: str, only: Subset | None = None) -> int:
        """The most a request in this class can be asked to cover at current quotes: the two dearest
        low-cost quotes, the mid rung and the last rung, each with the caller's half of the fee."""
        fee_bps, flat_fee = self.backend.fee_bps(), self.backend.flat_fee()
        quotes = self.quotes(task_class, only)
        middle, top = self._rungs(quotes)
        low = sorted((q.price for row, q in quotes.values() if "low_cost" in row.roles), reverse=True)[:2]
        return budget_for([*low, *([middle.price] if middle else []), top.price], fee_bps, flat_fee)

    def best_case(self, task_class: str) -> int:
        """The least an answered request in this class is charged at current quotes: the two cheapest low-cost
        quotes that may form a pair, each with the caller's half of the fee."""
        low = [(q.price, row.family, row.name.lower()) for row, q in self.quotes(task_class).values() if "low_cost" in row.roles]
        pairs = [
            [a, b] for (a, fa, na), (b, fb, nb) in combinations(low, 2)
            if (fa != fb or not self.market.cross_family) and (na != nb or not na)
        ]  # fmt: skip
        if not pairs:
            raise ApiError(503, "no_pair", "no two low-cost providers can form a pair for this task class")
        return budget_for(min(pairs, key=sum), self.backend.fee_bps(), self.backend.flat_fee())

    def answer_custodial(
        self, signer: Signer, prompt: str, task_class: str, budget: int, *, key_id: int | None, origin: str,
        train: bool = False, debit: bool = True, only: Subset | None = None,
        pair_cap: int | None = None, checks: Checks | None = None, prior: tuple[bytes, ...] | None = None,
    ) -> MarketResult:  # fmt: skip
        """A request paid from an API key's credit. The service signs the job authorization with a
        caller key it holds: custodial. The key is debited `budget` before any provider works and gets
        back whatever the job does not charge, so two requests can never spend the same credit."""
        with self.traced("custodial", origin, task_class) as trace:
            if origin == "trial" and self.market.trial_seconds > 0:
                trace.deadline = time.monotonic() + self.market.trial_seconds
            return self._answer_custodial(
                signer, prompt, task_class, budget, key_id=key_id, origin=origin, train=train, debit=debit, only=only,
                pair_cap=pair_cap, checks=checks, prior=prior,
            )

    @contextmanager
    def traced(self, custody: str, origin: str, task_class: str) -> Iterator[_Trace]:
        """Traces one request on this thread (see `_Trace`). On the way out, whatever happened: one
        `job_timing` log line, and one market_prepares row per provider asked to prepare. A request inside
        another traced request joins it."""
        outer = _trace()
        if outer is not None:
            yield outer
            return
        trace = _Trace("req_" + secrets.token_urlsafe(12), custody, origin, task_class)
        _traces.current = trace
        try:
            yield trace
        finally:
            _traces.current = None
            self._close_trace(trace)

    def _close_trace(self, trace: _Trace) -> None:
        try:
            log(
                _LOG, "job_timing", request_ref=trace.ref, custody=trace.custody, origin=trace.origin,
                task_class=trace.task_class, release=self.market.release, jobs=",".join(k for k, _, _ in trace.proposed),
                receipts=",".join(trace.receipts), total_ms=round((time.monotonic() - trace.began) * 1000),
                **{f"{k}_ms": v for k, v in trace.steps.items()},
            )  # fmt: skip
            final = trace.proposed[-1][0] if trace.proposed else ""
            rows = []
            # Those asked early: a provider still working is recorded as one that has not said. A mid or trusted
            # provider whose answer was used is in the job itself.
            early = [(a, f.result() if f.done() else None) for a, f in trace.early.items() if a not in trace.judges]
            for provider, report in [*trace.prepares, *early]:
                named = next((key for key, a, b in trace.proposed if provider in (a, b)), None)
                upstream = report.upstream if report is not None else {}
                try:
                    amount = max(0, int(upstream.get("amount", "0")))
                except ValueError:
                    amount = 0
                rows.append(
                    {
                        "request_ref": trace.ref, "release": self.market.release, "origin": trace.origin,
                        "task_class": trace.task_class, "provider": to_hex(provider),
                        "ready": None if report is None else report.ready,
                        "paid_now": None if report is None else report.paid_now,
                        "cost_nano": None if report is None else report.cost_nano,
                        "service": upstream.get("service", ""), "intent": upstream.get("intent", ""), "amount": amount,
                        "reference": upstream.get("reference", ""), "job_key": named or final, "in_job": named is not None,
                    }
                )  # fmt: skip
            self.db.add_prepares(rows)
        except Exception:  # noqa: BLE001 - telemetry must never fail a request
            _LOG.exception("request trace failed")

    def _answer_custodial(
        self, signer: Signer, prompt: str, task_class: str, budget: int, *, key_id: int | None, origin: str,
        train: bool, debit: bool, only: Subset | None, pair_cap: int | None, checks: Checks | None, prior: tuple[bytes, ...] | None = None,
    ) -> MarketResult:  # fmt: skip
        hold = f"hold:{secrets.token_urlsafe(9)}"
        if not debit:
            key_id_to_debit = None  # billed per job by the caller of this method (billing.py)
        else:
            key_id_to_debit = key_id
        if key_id_to_debit is not None and not self.store.debit(key_id_to_debit, budget, hold):
            raise ApiError(
                402, "insufficient_credit", "the key's credit does not cover this job's budget",
                required=budget, balance=self.store.balance(key_id_to_debit),
            )  # fmt: skip
        result: MarketResult | None = None
        attempts: list[str] = []
        try:
            failed: set[Address] = set()
            # A job in which a provider did not commit cannot settle: propose again. A provider that declined
            # (no answer) is passed over, one that failed is left out; the customer sees none of this.
            for _ in range(3):
                proposal = self.propose(signer.address, prompt, task_class, budget, exclude=failed, only=only, pair_cap=pair_cap, prior=prior)
                auth = proposal.authorization
                current = _trace()
                if current is not None:
                    current.started = True
                signature = signer.sign_digest(self.domain.digest(auth.job_key()))
                result = self.run(
                    prompt, task_class, auth, signature, origin=origin, custody="custodial", key_id=key_id, key_debited=debit
                )
                attempts.append(result.receipt_id)
                if result.settlement_status != "abandoned":
                    break
                failed |= set(result.attempt.failed)
        finally:
            charged = result.charged if result is not None else 0
            if key_id_to_debit is not None and budget > charged:
                self.store.credit(key_id_to_debit, budget - charged, f"release:{hold}", source=hold)
        assert result is not None
        result.attempts = attempts
        trace = _trace()
        result.asked_cost = trace.early_cost if trace is not None else 0
        self._finish(
            result, prompt, key_id, checks=checks,
            # A pair the buyer steered says nothing about whom the market should pick: it must not train selection.
            train=train and only is None and origin == "third_party",
        )
        return result

    def answer_signed(
        self, prompt: str, task_class: str, auth: JobAuthorization, signature: bytes, *, channel_id: str | None,
        checks: Checks | None = None,
    ) -> MarketResult:  # fmt: skip
        """A request whose authorization the caller signed itself: non-custodial. The service holds
        nothing of the caller's; the contract charges the caller's own credit."""
        origin = "operator" if auth.caller in self.market.operator_callers else "third_party"
        with self.traced("non_custodial", origin, task_class):
            result = self.run(prompt, task_class, auth, signature, origin=origin, custody="non_custodial", channel_id=channel_id)
        self._finish(result, prompt, None, train=False, checks=checks)
        return result

    def _finish(self, result: MarketResult, prompt: str, key_id: int | None, *, train: bool, checks: Checks | None) -> None:
        final = result.attempt
        result.evidence = findings(result.answer, checks)
        body = {
            "receipt_id": result.receipt_id,
            "status": result.status,
            "decided_by": result.decided_by,
            "task_class": result.task_class,
            "spec_hash": to_hex(keccak256(prompt.encode("utf-8"))),
            "prompt_chars": len(prompt),
            "answer": result.answer,
            "answer_hash": result.answer_hash,
            "providers": result.lines,
            "evidence": result.evidence,
            "charged": result.charged,
            "fee": result.event.fee if result.event else 0,
            "flat_fee": result.event.flat_fee if result.event else 0,
            "budget": final.auth.budget,
            "caller": to_hex(final.auth.caller),
            "billed": key_id is not None,
            "mode": "market",
        }
        self.store.save_receipt(result.receipt_id, key_id, result.status, result.charged if key_id is not None else 0, body)
        event = result.event
        if train and key_id is not None and event is not None and event.charged > 0 and result.status in ("agreed", "resolved"):
            pair = (to_hex(event.provider_a), to_hex(event.provider_b))
            judged = [(line["provider"], line["matched_final"]) for line in result.lines if line["role"] == "low_cost" and line["answered"]]
            self.store.train_record(
                key_id, result.task_class, pair, event.outcome is Outcome.AGREED, judged,
                daily_cap=self.settings.train_jobs_per_key_per_class_per_day,
                window_cap=self.settings.train_jobs_per_key_per_class_per_window,
                window_days=self.settings.train_window_days,
            )  # fmt: skip
        if self.market.flush_inline:
            flushed = self.flush()
            if flushed.get("settled") or flushed.get("simulated") or flushed.get("rejected"):
                proofs = self.db.proofs(result.receipt_id)
                statuses = [job["settlement_status"] for job in proofs["jobs"] if job["settlement_status"] != "abandoned"]
                if statuses:
                    result.settlement_status = statuses[-1]

    def accept_voucher(self, descriptor: ChannelDescriptor, cumulative_amount: int, signature: bytes) -> dict[str, Any]:
        """Takes a caller's channel voucher. With the in-memory backend it is redeemed at once. With the
        chain backend the relayer cannot send: it simulates the `pull` and stores the unsigned
        transaction for the operator, and the credit exists only after that transaction is sent."""
        chain_id = self.domain.chain_id
        if descriptor.payee != self.domain.verifying_contract or descriptor.operator != bytes(20):
            raise ApiError(400, "bad_channel", "the channel must pay the settlement contract and have no operator")
        if descriptor.token != self.market.token:
            raise ApiError(400, "bad_channel", "the channel holds another token")
        channel_id = descriptor.channel_id(chain_id)
        try:
            if isinstance(self.backend, MemorySettlement):
                digest = voucher_digest(channel_id, cumulative_amount, chain_id)
                if not valid_signature(descriptor.signer, digest, signature):
                    raise ApiError(400, "bad_voucher_signature", "the voucher is not signed by the channel's signer")
                received = self.backend.pull(descriptor, cumulative_amount, signature)
                return {"channel_id": to_hex(channel_id), "status": "pulled", "received": received}
            if not isinstance(self.backend, ChainSettlement):
                raise ApiError(501, "vouchers_not_supported", "this settlement backend cannot take vouchers")
            # On a chain the id and the digest come from the reserve itself, and the signer is recovered
            # here (the testnet reserve has no verifyVoucher). Then the `pull` is simulated.
            channel_id = self.backend.channel_id(descriptor)
            if not self.backend.voucher_valid(descriptor, cumulative_amount, signature):
                raise ApiError(400, "bad_voucher_signature", "the voucher is not signed by the channel's signer")
            transaction = self.backend.pull_transaction(descriptor, cumulative_amount, signature)
        except SettlementError as error:
            if "CapExceeded" in str(error):
                # The contract limits what one account, and all accounts together, may hold. The voucher
                # stays valid; one for a smaller cumulative amount fits.
                limits = self.deposit_limits(descriptor.payer)
                raise ApiError(
                    409, "deposit_cap_exceeded",
                    "the voucher would take the caller's credit, or the total held by the settlement contract, above "
                    f"the contract's deposit cap; at most {limits['room']} more can be credited to this caller now",
                    **limits,
                ) from None  # fmt: skip
            raise ApiError(400, "voucher_rejected", f"the voucher would not be accepted: {error}") from None
        voucher = {
            "descriptor": [to_hex(v) for v in (
                descriptor.payer, descriptor.payee, descriptor.operator, descriptor.token, descriptor.salt,
                descriptor.authorized_signer, descriptor.expiring_nonce_hash,
            )],
            "cumulative_amount": str(cumulative_amount), "signature": to_hex(signature),
        }  # fmt: skip
        batch_id = self.db.add_batch(0, transaction.to_json() | {"purpose": "pull", "voucher": voucher}, False)
        return {"channel_id": to_hex(channel_id), "status": "awaiting_operator", "batch": batch_id}

    # ---- settlement queue ----------------------------------------------------------------

    def flush(self, limit: int = 200) -> dict[str, Any]:
        """Submits every queued settlement whose time has come, as one batch, jobs with a mid or trusted
        answer first; then puts on record every such answer whose window is about to end (`watch`).

        With the in-memory backend the batch is settled here. With the chain backend nothing is sent:
        the batch is simulated and stored as an unsigned transaction for an operator, and its jobs
        wait as `simulated` until the operator records the transaction hash (`confirm`).
        """
        with self._flush_lock:
            if self.flush_lease is not None and not self.flush_lease():
                return {"submitted": 0, "settled": 0, "rejected": 0, "batch": None, "posted": [], "busy": True}
            try:
                result = self._flush(limit)
                result["posted"] = self.watch()
                stranded = self._refund_stranded()
                if stranded:
                    result["rejected"] = result.get("rejected", 0) + stranded
            finally:
                if self.flush_release is not None:
                    self.flush_release()
        return result

    def _refund_stranded(self) -> int:
        """Refunds jobs whose batch never settled them and which can no longer settle. The contract takes no
        settlement from a job's expiry on, so a job whose expiry passed (by `STRANDED_MARGIN`, to be clear
        of clock skew and a transaction mined in its last seconds) with its nonce still unused on chain is
        final: rejected and refunded in one transaction. A used nonce means a settlement this service did not
        see through: that job is marked for the operator and NOT refunded. A chain read that fails decides
        nothing; the next pass asks again."""
        if not self.refunds_stranded or self.refund_hook is None:
            return 0
        refundable = []
        for job in self.db.stranded(self.now() - STRANDED_MARGIN):
            try:
                auth = Settlement.from_json(job.settlement).auth
            except (KeyError, TypeError, ValueError):
                _LOG.error("job %s: expired in an unconfirmed batch and its settlement is unreadable; left for the operator", job.job_key)
                self.db.note(job.job_key, "STRANDED_UNREADABLE: settlement cannot be parsed; check by hand")
                continue
            try:
                # One block decides both: its time is past the expiry, and at that block the nonce is unused.
                used, block_time = self.backend.nonce_snapshot(auth.caller, auth.nonce)
            except Exception:  # noqa: BLE001 - a failed read decides nothing; the next pass asks again
                _LOG.exception("job %s: could not check whether its expired batch settled it", job.job_key)
                continue
            if not used and job.expiry + STRANDED_MARGIN >= block_time:
                continue  # the chain has not reached the point where this job is final
            if used:
                _LOG.error("job %s: expired in a batch never confirmed, but its nonce is used on chain; NOT refunded", job.job_key)
                self.db.note(job.job_key, "STRANDED_NONCE_USED: settled by a transaction this service did not confirm")
            else:
                refundable.append(job)
        refunded = self._reject(refundable, "EXPIRED_UNSETTLED: its batch never settled it", only_from=("simulated",))
        for job_key in refunded:
            log(_LOG, "stranded_job_refunded", job_key=job_key)
        return len(refunded)

    def _carried(self, s: Settlement) -> list[tuple[str, bytes, Callable[[], Any]]]:
        """The mid and trusted answers a settlement carries: for each, its name, the value the contract
        keeps when it is on record (the answer's struct hash), and the call that puts it there."""
        auth = s.auth
        job_key = auth.job_key()
        a, b = s.commitments()
        out: list[tuple[str, bytes, Callable[[], Any]]] = []
        if s.mid_hash != ZERO32:
            record = mid_hash(job_key, s.price_mid, a, b, s.mid_hash)
            out.append(("mid", record, lambda: self.backend.post_mid_answer(auth, s.price_mid, a, b, s.mid_hash, s.mid_sig)))
        if s.trusted_hash != ZERO32:
            record = trusted_hash(job_key, s.price_trusted, a, b, s.trusted_hash)
            out.append(
                ("trusted", record, lambda: self.backend.post_trusted_answer(auth, s.price_trusted, a, b, s.trusted_hash, s.trusted_sig))
            )  # fmt: skip
        return out

    def _on_record(self, s: Settlement) -> dict[str, bool]:
        """For each answer the settlement carries, whether the contract has it on record."""
        posted = self.backend.posted_evidence(s.auth.job_key())
        found = {"mid": posted.mid_answer, "trusted": posted.trusted_answer}
        return {name: found[name] == record for name, record, _ in self._carried(s)}

    def watch(self) -> list[dict[str, Any]]:
        """Answers at risk. A job that carries a mid or a trusted answer and is still not settled
        `post_margin` seconds before its answer window ends gets each such answer put on record
        (`postMidAnswer`, `postTrustedAnswer`): the contract then accepts that settlement until the job
        expires and refuses any settlement of the job that leaves the answer out. The in-memory backend
        records it; the chain backend returns the unsigned transaction, which is stored as a batch for
        the operator and logged as critical. A job whose window has already ended cannot be helped: its
        settlement is rejected as MidAnswerLate or TrustedAnswerLate."""
        now = self.now()
        out: list[dict[str, Any]] = []
        for job in self.db.at_risk(now + self.market.post_margin):
            try:
                s = Settlement.from_json(job.settlement)
            except (KeyError, TypeError, ValueError):
                self.db.mark_posted(job.job_key)  # an earlier contract version's job: nothing can be posted for it
                continue
            auth = s.auth
            deadline = min(auth.reveal_deadline + self.backend.trusted_window(), auth.expiry)
            if now >= deadline:
                _LOG.critical(
                    "the mid or trusted answer of job %s was neither settled nor posted before its window ended at %d; "
                    "its provider will not be paid for it", job.job_key, deadline,
                )  # fmt: skip
                self.db.mark_posted(job.job_key)  # nothing more can be done; do not report it again
                continue
            try:
                if self.backend.is_nonce_used(auth.caller, auth.nonce):
                    continue  # settled; the queue will catch up
                on_record = self._on_record(s)
            except SettlementError as error:
                _LOG.critical("cannot read what is on record for job %s: %s", job.job_key, error)
                continue
            built = False
            for name, _, post in self._carried(s):
                if on_record[name]:
                    continue
                function = "postMidAnswer" if name == "mid" else "postTrustedAnswer"
                try:
                    transaction = post()
                except SettlementError as error:
                    _LOG.critical("%s for job %s cannot be built: %s", function, job.job_key, error)
                    built = True  # look again on the next pass
                    continue
                entry: dict[str, Any] = {"job_key": job.job_key, "deadline": deadline, "batch": None, "function": function}
                if transaction is not None:
                    built = True
                    entry["batch"] = self.db.add_batch(
                        0, transaction.to_json() | {"purpose": f"post_{name}_answer", "job_key": job.job_key, "deadline": deadline},
                        False,
                    )  # fmt: skip
                    entry["transaction"] = transaction.to_json()
                    _LOG.critical(
                        "SEND NOW: %s for job %s must be included within %d s (before unix time %d); "
                        "unsigned transaction stored as batch %d",
                        function, job.job_key, deadline - now, deadline, entry["batch"],
                    )  # fmt: skip
                out.append(entry)
            # Built is not posted: only the chain says an answer is on record (below, next pass).
            self.db.mark_posted(job.job_key, POSTED_BUILT if built else POSTED_DONE)
        for job in self.db.at_risk(now + self.market.post_margin, built=True):
            if any(entry["job_key"] == job.job_key for entry in out):
                continue
            s = Settlement.from_json(job.settlement)
            auth = s.auth
            deadline = min(auth.reveal_deadline + self.backend.trusted_window(), auth.expiry)
            try:
                done = all(self._on_record(s).values()) or self.backend.is_nonce_used(auth.caller, auth.nonce)
            except SettlementError as error:
                _LOG.critical("cannot read whether the answers of job %s are on record: %s", job.job_key, error)
                continue
            if done:
                self.db.mark_posted(job.job_key)
            elif now >= deadline:
                _LOG.critical(
                    "the transactions posting the answers of job %s were built and not sent before its window ended "
                    "at %d; a provider will not be paid for it", job.job_key, deadline,
                )  # fmt: skip
                self.db.mark_posted(job.job_key)
            else:
                _LOG.critical(
                    "STILL NOT ON RECORD: the answers of job %s must be posted within %d s (before unix time %d); "
                    "the unsigned transactions are among the unsent batches", job.job_key, deadline - now, deadline,
                )  # fmt: skip
        return out

    def watch_in_thread(self, interval: float = 30.0) -> threading.Event:
        """Flushes every `interval` seconds in a daemon thread, so that jobs settle and mid and trusted answers
        are posted in time even when no request arrives. Set the returned event to stop it."""
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(interval):
                try:
                    self.flush()
                except Exception:  # noqa: BLE001 - the watcher must outlive one bad pass
                    _LOG.exception("settlement watcher pass failed; jobs are not being settled or posted")

        threading.Thread(target=loop, daemon=True, name="relayer-watcher").start()
        return stop

    def _flush(self, limit: int = 200) -> dict[str, Any]:
        due = self.db.due(limit)
        if not due:
            return {"submitted": 0, "settled": 0, "rejected": 0, "batch": None}
        now = self.now()
        expired = [job for job in due if job.expiry <= now]
        by_key = {job.job_key: job for job in due}
        rejected = len(self._reject(expired, "EXPIRED"))
        live, settlements, unreadable = [], [], []
        for job in due:
            if job.expiry <= now:
                continue
            try:
                settlements.append(Settlement.from_json(job.settlement))
                live.append(job)
            except (KeyError, TypeError, ValueError):
                unreadable.append(job)  # written for an earlier contract version: it can never be submitted
        rejected += len(self._reject(unreadable, OLD_FORMAT))
        if not live:
            return {"submitted": 0, "settled": 0, "rejected": rejected, "batch": None}
        try:
            if isinstance(self.backend, ChainSettlement):
                # One transaction for the operator: vouchers not yet redeemed, then the jobs.
                result = self.backend.submit(settlements, False, pulls=self._pending_vouchers())
            else:
                result = self.backend.submit(settlements, False)
        except SettlementError as error:
            # Jobs that pass alone but not together (one caller's credit): leave them queued for the operator.
            return {"submitted": len(live), "settled": 0, "rejected": rejected, "batch": None, "error": str(error)}
        batch_id = self.db.add_batch(
            len(result.settled), result.transaction.to_json() if result.transaction else None, result.final
        )
        settled_keys = [to_hex(event.job_key) for event in result.settled]
        # Every transition is taken only from `queued`, and what follows from one (a refund, telling the
        # providers) is done for the jobs this call moved and no others.
        settled_keys = self.db.mark(settled_keys, "settled" if result.final else "simulated", only_from=("queued",), batch_id=batch_id)
        adopted = 0
        for refused in result.rejected:
            job = by_key[to_hex(refused.job_key)]
            # The contract has an answer on record that this settlement lacks: take it from its event.
            if refused.reason in (Reason.MID_ANSWER_POSTED, Reason.TRUSTED_ANSWER_POSTED) and self._adopt_posted(job):
                adopted += 1  # stays queued; the next flush submits the rebuilt settlement
                continue
            if refused.reason == Reason.NONCE_USED:
                # This service hands out the caller's nonces, so a used one was used by a settlement of this job
                # (a transaction this service did not see through). It is not refunded: the operator checks its event.
                _LOG.error("job %s: its nonce is already used on chain; marked rejected WITHOUT a refund", job.job_key)
                self.db.reject([job], "NONCE_USED: settled by an earlier transaction; not refunded", only_from=("queued",))
                continue
            self._reject([job], refused.reason.name)
        if result.final:
            self._tell_providers(settled_keys)
        return {
            "submitted": len(live), "settled": len(result.settled) if result.final else 0,
            "simulated": 0 if result.final else len(result.settled),
            "rejected": len(result.rejected) - adopted + rejected, "adopted": adopted,
            "batch": batch_id, "transaction": result.transaction.to_json() if result.transaction else None,
        }  # fmt: skip

    def _adopt_posted(self, job: QueuedJob) -> bool:
        """A mid or trusted provider can put its answer on record itself (`postMidAnswer`,
        `postTrustedAnswer`) without ever giving it to this relayer; the contract then refuses every
        settlement of the job that leaves it out. The event of the post carries the whole answer (price,
        both commitments, answer hash, signature), so the settlement is rebuilt with it. Nothing is taken
        from the log on trust: the fields must hash to what `postedEvidence` says is on record.

        The request was answered long ago without this answer, so the customer is not charged for it: on
        a custodial job the operator bears what the rebuilt settlement charges beyond the key's debit."""
        try:
            s = Settlement.from_json(job.settlement)
            job_key = s.auth.job_key()
            posted = self.backend.posted_evidence(job_key)
            a, b = s.commitments()
            carried = {name: record for name, record, _ in self._carried(s)}
            changes: dict[str, Any] = {}
            for role, record, build in (("mid", posted.mid_answer, mid_hash), ("trusted", posted.trusted_answer, trusted_hash)):
                if record == ZERO32 or carried.get(role) == record:
                    continue
                found = self.backend.posted_answer(job_key, role)
                if found is None or build(job_key, found.price, a, b, found.answer_hash) != record:
                    _LOG.error("job %s: the %s answer on record could not be read from its event", job.job_key, role)
                    return False
                if role == "mid":
                    changes |= {"price_mid": found.price, "mid_hash": found.answer_hash, "mid_sig": found.signature}
                else:
                    changes |= {"price_trusted": found.price, "trusted_hash": found.answer_hash, "trusted_sig": found.signature}
            if not changes:
                return False
            rebuilt = replace(s, **changes)
            event = self._expected(rebuilt)
        except (KeyError, TypeError, ValueError, SettlementError) as error:
            _LOG.error("job %s: could not rebuild the settlement with the posted answer: %s", job.job_key, error)
            return False
        auth = s.auth
        both = s.answer_hash_a != ZERO32 and s.answer_hash_b != ZERO32
        if event.outcome is Outcome.UNRESOLVED:
            not_before = auth.reveal_deadline + self.backend.trusted_window()
        else:
            not_before = 0 if both else auth.reveal_deadline
        absorbed = max(0, event.charged - (job.charged - job.absorbed)) if job.key_id is not None else 0
        changed = self.db.adopt(
            job.job_key, settlement=rebuilt.to_json(), outcome=STATUS[event.outcome], decided_by=event.decided_by,
            agreed=event.outcome is Outcome.AGREED, paid=(event.paid_a, event.paid_b, event.paid_mid, event.paid_trusted),
            fee=event.fee, not_before=not_before, absorbed=absorbed,
        )  # fmt: skip
        if changed:
            _LOG.warning(
                "job %s: settlement rebuilt with the answer(s) its provider posted on-chain (%s); it now charges %d "
                "(was %d), of which the operator bears %d",
                job.job_key, ", ".join(sorted(changes)), event.charged, job.charged, absorbed,
            )  # fmt: skip
        return changed

    def _pending_vouchers(self) -> list[tuple[ChannelDescriptor, int, bytes]]:
        """Vouchers taken whose own `pull` transaction no operator has recorded as sent."""
        vouchers = []
        for batch in self.db.batches(unsent_only=True):
            voucher = (batch["transaction"] or {}).get("voucher")
            if voucher:
                fields = [from_hex(v) for v in voucher["descriptor"]]
                vouchers.append((ChannelDescriptor(*fields), int(voucher["cumulative_amount"]), from_hex(voucher["signature"])))
        return vouchers

    def _reject(self, jobs: Sequence[QueuedJob], reason: str, only_from: Sequence[str] = ("queued",)) -> list[str]:
        """Marks queued jobs rejected and gives a custodial job its charge back, both in one database
        transaction (`MarketStore.reject`): there is no moment at which a job is rejected and not refunded."""
        if not jobs:
            return []

        def refund(con: Connection, job: QueuedJob) -> None:
            if self.refund_hook is not None and self.refund_hook(con, job.receipt_id):
                return  # billed per job: the price comes back (billing.py)
            if not self.db.key_debited_in(con, job.job_key):
                # No price is recorded: the request is still running, and whoever records the price gives it back;
                # or a sweep ended the job and gave its hold back, and nobody ever will.
                self.db.owe_price_in(con, job.job_key)
                return
            debited = job.charged - job.absorbed  # what the key paid for this job
            if job.key_id is not None and debited > 0:
                self.store.credit_in(con, job.key_id, debited, f"refund:{job.receipt_id}")

        return self.db.reject(jobs, reason, only_from=only_from, refund=refund)

    def _tell_providers(self, job_keys: Sequence[str]) -> None:
        rows = {row.address: row for row in self.db.providers()}

        def tell(job_key: str) -> None:
            settlement = self.db.job_settlement(job_key)
            if settlement is None:
                return
            auth = settlement["auth"]
            for name in ("provider_a", "provider_b", "mid_provider", "trusted_provider"):
                row = rows.get(auth.get(name, ""))
                if row is not None:
                    self._client(row.endpoint, row.access_token).settled(from_hex(job_key, 32))

        list(self._pool.map(tell, job_keys))

    def confirm(
        self, batch_id: int, tx_hash: str, find: Callable[[JobAuthorization], JobSettled | None],
        pulled: Callable[[str, Mapping[str, Any]], bool] | None = None, succeeded: bool = False,
    ) -> dict[str, Any]:  # fmt: skip
        """An operator sent a batch. Nothing is taken on the operator's word: the batch is recorded as
        sent (and leaves the unsent ones) only when the chain shows what it was for.

        - settlement batch: every job whose `JobSettled` event `find` reads back, equal to what was
          simulated, is marked settled; the hash is recorded once at least one was found. With
          `succeeded` (the transaction was included and did not revert) a job without its event whose
          nonce is still unused was refused by the contract: it goes back to the queue once, to be
          simulated again. A used nonce without the event is never taken as settled: the job waits;
        - `pull` batch: `pulled(tx_hash, voucher)` must find the redemption in that transaction. Until
          it does the voucher stays among those the next settlement batch carries;
        - `postMidAnswer` or `postTrustedAnswer` batch: the contract must show that answer on record (or
          the job settled).
        """
        if not (tx_hash.startswith("0x") and len(tx_hash) == 66):
            raise ValueError("tx_hash must be a 32-byte hex string")
        batch = next((b for b in self.db.batches() if b["id"] == batch_id), None)
        if batch is None:
            return {"confirmed": 0, "not_found": 0}
        transaction = batch["transaction"] or {}
        if transaction.get("voucher") is not None:
            done = pulled is not None and pulled(tx_hash, transaction["voucher"])
            if done:
                self.db.set_batch_hash(batch_id, tx_hash)
            return {"confirmed": 0, "not_found": 0, "pulled": done}
        purpose = str(transaction.get("purpose", ""))
        if purpose in ("post_mid_answer", "post_trusted_answer"):
            stored = self.db.job_settlement(str(transaction.get("job_key", "")))
            done = False
            if stored is not None:
                settlement = Settlement.from_json(stored)
                on_record = self._on_record(settlement)
                settled = self.backend.is_nonce_used(settlement.auth.caller, settlement.auth.nonce)
                done = settled or on_record.get("mid" if purpose == "post_mid_answer" else "trusted", False)
                if settled or all(on_record.values()):
                    self.db.mark_posted(str(transaction["job_key"]))
            if done:
                self.db.set_batch_hash(batch_id, tx_hash)
            return {"confirmed": 0, "not_found": 0, "posted": done}
        confirmed, refused, missing = [], [], 0
        for job_key in self.db.batch_jobs(batch_id):
            stored = self.db.job_settlement(job_key)
            if stored is None:
                continue
            settlement = Settlement.from_json(stored)
            event = find(settlement.auth)
            if event is not None and event == self._expected(settlement):
                confirmed.append(job_key)
            elif succeeded and not self.backend.is_nonce_used(settlement.auth.caller, settlement.auth.nonce):
                refused.append(job_key)
            else:
                missing += 1
        requeued = self.db.requeue(refused, f"{tx_hash} did not settle it") if refused else []
        missing += len(refused) - len(requeued)
        if confirmed or requeued:
            self.db.set_batch_hash(batch_id, tx_hash)
        confirmed = self.db.mark(confirmed, "settled", only_from=("simulated",), batch_id=batch_id)
        self._tell_providers(confirmed)
        out: dict[str, Any] = {"confirmed": len(confirmed), "not_found": missing}
        if requeued:
            out["requeued"] = len(requeued)
        return out
