"""The relayer: the off-chain middle of the provider market.

It keeps the list of registered providers, collects their signed quotes, picks the pair for a job,
runs commit, the exchange of commitments and reveal between the providers, asks the trusted provider
when the two disagree, builds the settlement the contract accepts, and submits settlements in
batches through a `SettlementBackend`. It holds no provider key and moves no money: who is paid is
decided by the contract from signatures the relayer only carries.

What the relayer is trusted for, and what it is not:
- it cannot pay a provider the caller did not name or more than the caller's maximum prices and
  budget, cannot forge an answer, and cannot make a provider's answer look different (the contract
  checks every signature);
- it can refuse to serve, and it chooses when a settlement is submitted. In the three-rung ladder it
  is also the relayer, not the contract, that drops a first job whose middle provider matched neither
  low-cost answer (see `Relayer.run`).
"""

from __future__ import annotations

import logging
import random
import secrets
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from vw_client import PairingPolicy
from vw_client.canonical import answer_hash, canonical, keccak256, task_class_id
from vw_client.model import Address, ProviderRecord
from vw_client.provider_protocol import (
    CommitReply,
    ProtocolError,
    ProviderClient,
    Quote,
    Registration,
    RevealReply,
    TrustedReply,
)
from vw_client.ranking import NotEnoughProviders
from vw_client.selection import select_pair_by_agreement
from vw_client.settlement import (
    ZERO32,
    Domain,
    JobAuthorization,
    JobSettled,
    Outcome,
    Settlement,
    Signer,
    charge_for,
    commit_hash,
    commitment_of,
    expected_event,
    from_hex,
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
from .errors import ApiError
from .market_store import MarketStore, ProviderRow
from .safe_http import EndpointRefused, Resolver, guarded_client, vet
from .selection_state import shared_state
from .store import Store

STATUS = {Outcome.AGREED: "agreed", Outcome.ESCALATED: "resolved", Outcome.UNRESOLVED: "no_answer"}


_LOG = logging.getLogger("vw_service.relayer")


@dataclass(frozen=True)
class MarketSettings:
    token: Address
    reveal_window: int = 120  # seconds from proposal to the reveal deadline
    settle_grace: int = 600  # seconds after the trusted window in which an unresolved job can still be settled
    max_fee_bps: int = 200  # what authorizations allow; must be at least the contract's fee
    cross_family: bool = True  # agreement counts only between two different vendor families
    ladder: bool = True  # three rungs when two trusted-role providers are available
    auto_approve: bool = False  # False: a registration waits for the operator
    allow_loopback_http: bool = False  # tests and local runs only
    registration_max_age: int = 600
    top_trusted: Address | None = None  # which trusted provider is the last rung; None: the dearest
    middle: Address | None = None  # which trusted-role provider is the middle rung; None: the cheapest other
    operator_callers: frozenset[Address] = frozenset()  # caller addresses that are the operator's own
    provider_timeout: float = 120.0
    quote_cache_seconds: int = 30  # how long a provider's signed quote is reused before asking again
    flush_inline: bool = True  # submit due settlements right after each request; False: only when `flush` is called
    # A job with a trusted answer that is still unsettled this long before its trusted window ends gets
    # that answer put on record with postTrustedAnswer, so that it can still settle after the window.
    post_margin: int = 300

    def __post_init__(self) -> None:
        if self.reveal_window < 10 or self.settle_grace < 60:
            raise ValueError("reveal_window must be at least 10 seconds and settle_grace at least 60")


@dataclass(frozen=True)
class Proposal:
    """Unsigned authorizations for one request: one, or two for the three-rung ladder (the first names
    the middle provider in the trusted role, the second the trusted provider)."""

    task_class: str
    authorizations: tuple[JobAuthorization, ...]
    quotes: tuple[Quote, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "task_class": self.task_class,
            "authorizations": [auth.to_json() for auth in self.authorizations],
            "quotes": [quote.to_json() for quote in self.quotes],
        }


@dataclass
class Attempt:
    """One job run through the protocol."""

    auth: JobAuthorization
    status: str  # "settle" | "superseded" | "abandoned"
    settlement: Settlement | None = None
    not_before: int = 0
    settle_by: int = 0  # with a trusted answer: the end of its trusted window (or the expiry, if sooner)
    answer: str | None = None
    reason: str = ""
    upstream: dict[str, dict[str, str]] = field(default_factory=dict)  # provider hex -> its reported purchase
    answers: dict[str, str] = field(default_factory=dict)  # provider hex -> canonical answer it gave
    failed: tuple[Address, ...] = ()  # low-cost providers that did not commit
    role: str = "trusted"  # what the job's trusted party is in this request: "middle" or "trusted"


@dataclass
class MarketResult:
    receipt_id: str
    status: str  # agreed | resolved | no_answer
    answer: str | None
    answer_hash: str | None
    task_class: str
    attempts: list[Attempt]
    event: JobSettled | None  # what the settlement of the deciding job pays, as computed off-chain
    settlement_status: str  # settled | queued | simulated | rejected | abandoned
    charged: int
    lines: list[dict[str, Any]]


ENDPOINT_UNUSABLE = (
    "the endpoint cannot be used: it must be an https URL on a public host that answers the provider protocol "
    "as the registering provider, for this chain, contract and token"
)


def endpoint_allowed(endpoint: str, allow_loopback_http: bool, resolver: Resolver | None = None) -> bool:
    """A provider endpoint must be an https URL whose host resolves only to public addresses (see
    `safe_http`). This is the check at registration; the same check runs again, with the connection
    pinned to the checked address, on every request the relayer makes."""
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
        self._http = guarded_client(
            allow_loopback=market.allow_loopback_http, resolver=resolver, inner=transport, timeout=market.provider_timeout
        )
        self._rng = rng or random.SystemRandom()
        self._clock = clock or backend.now
        self._lock = threading.Lock()  # selection and admission
        self._flush_lock = threading.Lock()  # one flush at a time in this process
        self._quotes: dict[tuple[str, str], Quote] = {}
        self._quote_seen: dict[tuple[str, str], int] = {}
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="relayer")
        self.policy = PairingPolicy(
            explore_bps=settings.pair_explore_bps, min_jobs=settings.pair_min_jobs, prior_weight=settings.pair_prior_weight
        )
        if backend.fee_bps() > market.max_fee_bps:
            raise ValueError("the contract's fee is above what this relayer's authorizations allow")

    def now(self) -> int:
        return int(self._clock())

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._http.close()

    def _client(self, endpoint: str, token: str = "") -> ProviderClient:
        """`token` is the provider's own access token from its signed registration; it goes only to that
        provider's endpoint, and only through the guarded client."""
        return ProviderClient(endpoint, self._http, self.market.provider_timeout, token)

    # ---- registration ------------------------------------------------------------------

    def register(self, registration: Registration, kind: str = "independent") -> ProviderRow:
        """Accepts a registration signed by the provider's key. The provider at the endpoint must answer
        as that address, on this chain and contract. New providers wait for the operator's approval
        unless `auto_approve` is set, and so does an approved provider that changes its endpoint, task
        classes, roles or family: it is offered no job until approved again."""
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
        if not endpoint_allowed(registration.endpoint, self.market.allow_loopback_http, self._resolver):
            raise unusable
        unknown = [c for c in registration.task_classes if c not in self.settings.task_classes]
        if unknown or not registration.task_classes:
            raise ApiError(400, "unknown_task_class", "task_classes must be among this market's classes")
        if not registration.roles or any(role not in ("low_cost", "trusted") for role in registration.roles):
            raise ApiError(400, "bad_roles", "roles must be low_cost, trusted or both")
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
        address = to_hex(registration.provider)
        status = "approved" if self.market.auto_approve else "pending"
        stored = self.db.save_provider(
            address, registration.endpoint, registration.task_classes, registration.roles, registration.family,
            kind, status, registration.issued_at, to_hex(registration.signature), registration.access_token,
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
            quote = self._client(row.endpoint, row.access_token).quote(task_class)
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

    def quotes(self, task_class: str) -> dict[str, tuple[ProviderRow, Quote]]:
        rows = [row for row in self.db.providers("approved") if task_class in row.task_classes]
        found = list(self._pool.map(lambda row: self._quote(row, task_class), rows))
        return {row.address: (row, quote) for row, quote in zip(rows, found, strict=True) if quote is not None}

    def _rungs(self, quotes: Mapping[str, tuple[ProviderRow, Quote]]) -> tuple[Quote | None, Quote]:
        """(middle rung or None, last rung): trusted-role providers the contract's allowlist accepts."""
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
        others = [q for q in trusted if q.provider != top.provider and q.price < top.price]
        middle = None
        if self.market.ladder and others:
            middle = next((q for q in others if q.provider == self.market.middle), None) or min(
                others, key=lambda q: (q.price, q.provider)
            )
        return middle, top

    def propose(
        self, caller: Address, prompt: str, task_class: str, budget: int, nonces: Sequence[int],
        exclude: Collection[Address] = (),
    ) -> Proposal:  # fmt: skip
        """Picks the pair and writes the authorizations the caller is to sign. Changes nothing."""
        if task_class not in self.settings.task_classes:
            raise ApiError(400, "unknown_task_class", "that task class is not served")
        fee_bps = self.backend.fee_bps()
        quotes = self.quotes(task_class)
        middle, top = self._rungs(quotes)
        outside = {top.provider} | ({middle.provider} if middle else set())
        class_id = task_class_id(task_class)
        low_cost = {
            address: (row, quote)
            for address, (row, quote) in quotes.items()
            if "low_cost" in row.roles and quote.provider not in outside and quote.provider not in (caller, *exclude)
        }
        names = {address: quote.provider for address, (_, quote) in low_cost.items()}
        with self._lock:
            history, reputation = shared_state(self.store, self.settings, task_class, class_id, names)
            records = [
                ProviderRecord(quote.provider, class_id, *reputation.get(quote.provider, (0, 0)), quote.price)
                for _, quote in low_cost.values()
            ]
            reserved = charge_for(top.price, fee_bps)
            try:
                first, second = select_pair_by_agreement(
                    records, history, class_id, budget, self._rng, fee_bps,
                    trusted_cost=charge_for((middle or top).price, fee_bps), max_total_cost=budget - reserved,
                    policy=self.policy,
                    families={q.provider: row.family for row, q in low_cost.values()} if self.market.cross_family else None,
                )  # fmt: skip
            except NotEnoughProviders:
                raise ApiError(
                    503, "no_provider_pair", "no pair of low-cost providers fits the budget for this task class"
                ) from None
        now = self.now()
        reveal_deadline = now + self.market.reveal_window
        expiry = reveal_deadline + self.backend.trusted_window() + self.market.settle_grace
        rungs = [judge for judge in (middle, top) if judge is not None]
        if len(nonces) < len(rungs) or len(set(nonces)) != len(nonces):
            raise ApiError(400, "nonces_needed", f"{len(rungs)} distinct unused nonces are needed", needed=len(rungs))
        authorizations = []
        for nonce, judge in zip(nonces, rungs, strict=False):
            worst = charge_for(first.price, fee_bps) + charge_for(second.price, fee_bps) + charge_for(judge.price, fee_bps)
            authorization = JobAuthorization(
                caller=caller, nonce=nonce, token=self.market.token, provider_a=first.address,
                provider_b=second.address, trusted_provider=judge.provider, task_class=class_id,
                spec_hash=keccak256(prompt.encode("utf-8")), max_price_a=first.price, max_price_b=second.price,
                max_price_trusted=judge.price, max_fee_bps=self.market.max_fee_bps, budget=min(budget, worst),
                reveal_deadline=reveal_deadline, expiry=expiry,
            )  # fmt: skip
            authorizations.append(authorization)
        used = [quotes[to_hex(address)][1] for address in (first.address, second.address, *(j.provider for j in rungs))]
        return Proposal(task_class, tuple(authorizations), tuple(used))

    # ---- admission -----------------------------------------------------------------------

    def admit(self, prompt: str, task_class: str, signed: Sequence[tuple[JobAuthorization, bytes]]) -> dict[str, ProviderRow]:
        """Checks signed authorizations before any provider works: the parties are approved providers
        in the right roles, the signatures are the caller's, and the caller's credit at the contract
        covers the budgets of all its open jobs and is locked until these jobs expire."""
        if not signed or len(signed) > 2:
            raise ApiError(400, "bad_authorizations", "one authorization, or two for the three-rung ladder")
        rows = {row.address: row for row in self.db.providers("approved")}
        first = signed[0][0]
        now = self.now()
        fee_bps = self.backend.fee_bps()
        class_id = task_class_id(task_class)
        for auth, signature in signed:
            parties = (auth.provider_a, auth.provider_b, auth.trusted_provider)
            if any(to_hex(p) not in rows for p in parties):
                raise ApiError(400, "unknown_provider", "an authorization names a provider that is not approved")
            if any("low_cost" not in rows[to_hex(p)].roles or task_class not in rows[to_hex(p)].task_classes for p in parties[:2]):
                raise ApiError(400, "wrong_role", "provider A and B must be low-cost providers of this task class")
            if "trusted" not in rows[to_hex(auth.trusted_provider)].roles or not self.backend.is_trusted_provider(auth.trusted_provider):
                raise ApiError(400, "wrong_role", "the trusted provider is not on the contract's allowlist")
            if (auth.caller, auth.provider_a, auth.provider_b, auth.token) != (first.caller, first.provider_a, first.provider_b, self.market.token):
                raise ApiError(400, "bad_authorizations", "the authorizations must share caller, pair and token")
            if len({auth.caller, *parties}) != 4:
                raise ApiError(400, "bad_authorizations", "caller and providers must be four distinct addresses")
            if auth.spec_hash != keccak256(prompt.encode("utf-8")) or auth.task_class != class_id:
                raise ApiError(400, "bad_authorizations", "the authorization is for another prompt or task class")
            if auth.max_fee_bps < fee_bps:
                raise ApiError(400, "fee_above_max", "the authorization allows a lower fee than the contract takes")
            if auth.reveal_deadline - now < 10 or auth.expiry - auth.reveal_deadline < self.backend.trusted_window() + 60:
                raise ApiError(400, "too_late", "the authorization leaves too little time")
            if self.backend.is_nonce_used(auth.caller, auth.nonce):
                raise ApiError(409, "nonce_used", "that nonce is already used")
            if not valid_signature(auth.caller, self.domain.digest(auth.job_key()), signature):
                raise ApiError(400, "bad_caller_signature", "an authorization is not signed by its caller")
        if len(signed) == 2 and (signed[0][0].nonce == signed[1][0].nonce or signed[0][0].trusted_provider == signed[1][0].trusted_provider):
            raise ApiError(400, "bad_authorizations", "the two authorizations need different nonces and trusted providers")
        budgets = sum(auth.budget for auth, _ in signed)
        latest = max(auth.expiry for auth, _ in signed)
        with self._lock:
            credit = self.backend.credit_of(self.market.token, first.caller)
            open_budget = self.db.open_budget(to_hex(first.caller))
            if credit < open_budget + budgets:
                raise ApiError(
                    402, "insufficient_credit", "the caller's credit at the settlement contract does not cover its open jobs",
                    required=open_budget + budgets, available=credit,
                )  # fmt: skip
            if self.backend.locked_until(self.market.token, first.caller) < latest:
                raise ApiError(402, "credit_not_locked", "the caller's credit must be locked until the job expires", until=latest)
        return rows

    # ---- one job through the protocol ----------------------------------------------------

    def _attempt(
        self, rows: Mapping[str, ProviderRow], auth: JobAuthorization, signature: bytes, prompt: str, task_class: str,
        must_match: bool,
    ) -> Attempt:  # fmt: skip
        job_key = auth.job_key()
        digest = self.domain.digest
        sides = {"a": auth.provider_a, "b": auth.provider_b}
        clients = {
            side: self._client(rows[to_hex(address)].endpoint, rows[to_hex(address)].access_token)
            for side, address in sides.items()
        }
        attempt = Attempt(auth, "abandoned", role="middle" if must_match else "trusted")

        def commit(side: str) -> CommitReply | None:
            try:
                reply = clients[side].commit(auth, signature, prompt, task_class)
            except ProtocolError:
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

        commit_a, commit_b = self._pool.map(commit, ("a", "b"))
        for side, reply in (("a", commit_a), ("b", commit_b)):
            if reply is not None and reply.upstream:
                attempt.upstream[to_hex(sides[side])] = dict(reply.upstream)
        if commit_a is None or commit_b is None:
            # The contract needs both commitments: without them the job cannot be settled at all.
            attempt.reason = "a low-cost provider did not commit"
            attempt.failed = tuple(sides[side] for side, reply in (("a", commit_a), ("b", commit_b)) if reply is None)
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
        if reveal_a is not None and reveal_b is not None and reveal_a.answer_hash == reveal_b.answer_hash:
            attempt.status, attempt.settlement = "settle", Settlement(auth, **fields)
            attempt.answer = attempt.answers[to_hex(auth.provider_a)]
            return attempt

        judge = rows[to_hex(auth.trusted_provider)]
        answer: TrustedReply | None
        try:
            answer = self._client(judge.endpoint, judge.access_token).trusted(auth, signature, prompt, task_class, commit_a, commit_b)
            struct = trusted_hash(job_key, answer.price, commit_a.commitment, commit_b.commitment, answer.answer_hash)
            if not (
                0 < answer.price <= auth.max_price_trusted
                and bool(canonical(answer.answer))
                and answer.answer_hash == answer_hash(answer.answer)
                and valid_signature(auth.trusted_provider, digest(struct), answer.signature)
            ):
                answer = None
        except ProtocolError:
            answer = None
        if answer is not None:
            attempt.answers[to_hex(auth.trusted_provider)] = canonical(answer.answer).decode("utf-8")
            if answer.upstream:
                attempt.upstream[to_hex(auth.trusted_provider)] = dict(answer.upstream)
        revealed = {r.answer_hash for r in (reveal_a, reveal_b) if r is not None}
        if must_match and (answer is None or answer.answer_hash not in revealed):
            # The middle rung decides only when it sides with a low-cost answer. This job is dropped:
            # nothing about it is submitted, nobody is paid from it, its nonce stays unused.
            attempt.status, attempt.reason = "superseded", "the middle provider matched neither low-cost answer"
            return attempt
        attempt.status = "settle"
        if answer is None:
            attempt.settlement = Settlement(auth, **fields)
            attempt.not_before = auth.reveal_deadline + self.backend.trusted_window()
            attempt.reason = "no trusted answer"
            return attempt
        fields |= {"price_trusted": answer.price, "trusted_hash": answer.answer_hash, "trusted_sig": answer.signature}
        attempt.settlement = Settlement(auth, **fields)
        attempt.not_before = 0 if both else auth.reveal_deadline
        # From revealDeadline + trustedWindow on the contract takes this answer only if it was posted
        # on-chain before then: the job must be settled, or the answer posted, by that time.
        attempt.settle_by = min(auth.reveal_deadline + self.backend.trusted_window(), auth.expiry)
        attempt.answer = attempt.answers[to_hex(auth.trusted_provider)]
        return attempt

    def run(
        self,
        prompt: str,
        task_class: str,
        signed: Sequence[tuple[JobAuthorization, bytes]],
        *,
        origin: str,
        custody: str,
        key_id: int | None = None,
        channel_id: str | None = None,
    ) -> MarketResult:
        """Runs a request: one job, or the three-rung ladder as two.

        Three rungs on a contract that knows two low-cost providers and one trusted provider: the
        first authorization names the middle provider as `trustedProvider`. If the low-cost pair
        agrees, that job settles as Agreed. If not, the middle provider answers; when its answer equals
        a revealed low-cost answer the job settles as Escalated with the middle provider paid as the
        trusted party. Otherwise that job is dropped unsettled and the second authorization, naming
        the real trusted provider, is run with the same pair: the providers sign commit and reveal
        again for the new job key and reuse the answer they already bought.
        """
        rows = self.admit(prompt, task_class, signed)
        receipt_id = "rcpt_" + secrets.token_urlsafe(16)
        attempts: list[Attempt] = []
        for index, (auth, signature) in enumerate(signed):
            attempt = self._attempt(rows, auth, signature, prompt, task_class, must_match=index + 1 < len(signed))
            attempts.append(attempt)
            if attempt.status != "superseded":
                break
        final = attempts[-1]
        fee_bps = self.backend.fee_bps()
        event = expected_event(final.settlement, fee_bps) if final.settlement is not None else None
        for position, attempt in enumerate(attempts):
            auth = attempt.auth
            job_key = to_hex(auth.job_key())
            deciding = attempt is final and event is not None
            self.db.add_job(
                job_key=job_key, receipt_id=receipt_id, origin=origin, custody=custody, key_id=key_id,
                caller=to_hex(auth.caller), task_class=task_class, provider_a=to_hex(auth.provider_a),
                provider_b=to_hex(auth.provider_b), trusted=to_hex(auth.trusted_provider),
                status="queued" if attempt.status == "settle" else attempt.status, budget=auth.budget,
                expiry=auth.expiry, outcome=STATUS[event.outcome] if deciding and event else None,
                agreed=bool(deciding and event and event.outcome is Outcome.AGREED),
                paid=(event.paid_a, event.paid_b, event.paid_trusted) if deciding and event else (0, 0, 0),
                fee=event.fee if deciding and event else 0, not_before=attempt.not_before,
                settlement=attempt.settlement.to_json() if attempt.settlement else None, channel_id=channel_id,
                reason=attempt.reason or None, position=position, settle_by=attempt.settle_by,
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
        answer = final.answer if status != "no_answer" else None
        lines = self._lines(attempts, event)
        return MarketResult(
            receipt_id=receipt_id, status=status, answer=answer,
            answer_hash=to_hex(event.final_hash) if event is not None and status != "no_answer" else None,
            task_class=task_class, attempts=attempts, event=event,
            settlement_status="queued" if final.status == "settle" else final.status,
            charged=event.charged if event is not None else 0, lines=lines,
        )  # fmt: skip

    def _lines(self, attempts: Sequence[Attempt], event: JobSettled | None) -> list[dict[str, Any]]:
        """One line per provider that took part: role, whether it answered, whether it matched, what it is paid."""
        final = attempts[-1].auth
        roles: dict[str, str] = {to_hex(final.provider_a): "low_cost", to_hex(final.provider_b): "low_cost"}
        for attempt in attempts:
            trusted = to_hex(attempt.auth.trusted_provider)
            if trusted in attempt.answers or attempt.upstream.get(trusted):
                roles[trusted] = attempt.role
        answers: dict[str, str] = {}
        upstream: dict[str, dict[str, str]] = {}
        for attempt in attempts:
            answers |= attempt.answers
            upstream |= attempt.upstream
        lines = []
        for address, role in roles.items():
            paid = event.paid(from_hex(address, 20)) if event is not None and from_hex(address, 20) in (
                event.provider_a, event.provider_b, event.trusted_provider
            ) else 0  # fmt: skip
            text = answers.get(address)
            lines.append(
                {
                    "provider": address, "role": role, "answered": text is not None, "canonical_answer": text,
                    "matched_final": bool(event and text is not None and answer_hash(text) == event.final_hash),
                    "paid": paid, "upstream": upstream.get(address),
                }
            )  # fmt: skip
        return lines

    # ---- the two ways a request arrives ----------------------------------------------------

    def worst_case(self, task_class: str) -> int:
        """The most a request in this class can be charged at current quotes: the two dearest low-cost
        quotes plus the last rung, each with the caller's half of the fee."""
        fee_bps = self.backend.fee_bps()
        quotes = self.quotes(task_class)
        _, top = self._rungs(quotes)
        low = sorted((q.price for row, q in quotes.values() if "low_cost" in row.roles), reverse=True)[:2]
        return sum(charge_for(price, fee_bps) for price in (*low, top.price))

    def answer_custodial(
        self, signer: Signer, prompt: str, task_class: str, budget: int, *, key_id: int | None, origin: str,
        train: bool = False,
    ) -> MarketResult:  # fmt: skip
        """A request paid from an API key's credit. The service signs the job authorizations with a
        caller key it holds: custodial. The key is debited `budget` before any provider works and gets
        back whatever the job does not charge, so two requests can never spend the same credit."""
        hold = f"hold:{secrets.token_urlsafe(9)}"
        if key_id is not None and not self.store.debit(key_id, budget, hold):
            raise ApiError(
                402, "insufficient_credit", "the key's credit does not cover this job's budget",
                required=budget, balance=self.store.balance(key_id),
            )  # fmt: skip
        result: MarketResult | None = None
        try:
            failed: set[Address] = set()
            for _ in range(2):  # a job in which a provider never committed cannot settle: try one other pair
                nonces = [secrets.randbits(160) for _ in range(2)]
                proposal = self.propose(signer.address, prompt, task_class, budget, nonces, exclude=failed)
                signed = [(auth, signer.sign_digest(self.domain.digest(auth.job_key()))) for auth in proposal.authorizations]
                result = self.run(prompt, task_class, signed, origin=origin, custody="custodial", key_id=key_id)
                if result.settlement_status != "abandoned":
                    break
                failed |= set(result.attempts[-1].failed)
        finally:
            charged = result.charged if result is not None else 0
            if key_id is not None and budget > charged:
                self.store.credit(key_id, budget - charged, f"release:{hold}")
        assert result is not None
        self._finish(result, prompt, key_id, train=train and origin == "third_party")
        return result

    def answer_signed(
        self, prompt: str, task_class: str, signed: Sequence[tuple[JobAuthorization, bytes]], *, channel_id: str | None
    ) -> MarketResult:
        """A request whose authorizations the caller signed itself: non-custodial. The service holds
        nothing of the caller's; the contract charges the caller's own credit."""
        origin = "operator" if signed and signed[0][0].caller in self.market.operator_callers else "third_party"
        result = self.run(prompt, task_class, signed, origin=origin, custody="non_custodial", channel_id=channel_id)
        self._finish(result, prompt, None, train=False)
        return result

    def _finish(self, result: MarketResult, prompt: str, key_id: int | None, *, train: bool) -> None:
        final = result.attempts[-1]
        body = {
            "receipt_id": result.receipt_id,
            "status": result.status,
            "task_class": result.task_class,
            "spec_hash": to_hex(keccak256(prompt.encode("utf-8"))),
            "prompt_chars": len(prompt),
            "answer": result.answer,
            "answer_hash": result.answer_hash,
            "providers": result.lines,
            "charged": result.charged,
            "fee": result.event.fee if result.event else 0,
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
                statuses = [job["settlement_status"] for job in proofs["jobs"] if job["settlement_status"] not in ("superseded", "abandoned")]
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
        """Submits every queued settlement whose time has come, as one batch, jobs with a trusted answer
        first; then puts on record every trusted answer whose window is about to end (`watch`).

        With the in-memory backend the batch is settled here. With the chain backend nothing is sent:
        the batch is simulated and stored as an unsigned transaction for an operator, and its jobs
        wait as `simulated` until the operator records the transaction hash (`confirm`).
        """
        with self._flush_lock:
            result = self._flush(limit)
            result["posted"] = self.watch()
        return result

    def watch(self) -> list[dict[str, Any]]:
        """Trusted answers at risk. A job that carries a trusted answer and is still not settled
        `post_margin` seconds before its trusted window ends gets the answer put on record with
        `postTrustedAnswer`: the contract then accepts that settlement until the job expires and refuses
        to settle the job as unresolved. The in-memory backend records it; the chain backend returns the
        unsigned transaction, which is stored as a batch for the operator and logged as critical. A job
        whose window has already ended cannot be helped: its settlement is rejected as TrustedAnswerLate."""
        now = self.now()
        out: list[dict[str, Any]] = []
        for job in self.db.at_risk(now + self.market.post_margin):
            s = Settlement.from_json(job.settlement)
            auth = s.auth
            deadline = min(auth.reveal_deadline + self.backend.trusted_window(), auth.expiry)
            if now >= deadline:
                _LOG.critical(
                    "trusted answer of job %s was neither settled nor posted before its window ended at %d; "
                    "the trusted provider will not be paid for it", job.job_key, deadline,
                )  # fmt: skip
                self.db.mark_posted(job.job_key)  # nothing more can be done; do not report it again
                continue
            job_key = auth.job_key()
            commitment_a = commitment_of(job_key, auth.provider_a, s.answer_hash_a, s.salt_a) if s.answer_hash_a != ZERO32 else s.commitment_a
            commitment_b = commitment_of(job_key, auth.provider_b, s.answer_hash_b, s.salt_b) if s.answer_hash_b != ZERO32 else s.commitment_b
            try:
                if self.backend.is_nonce_used(auth.caller, auth.nonce):
                    continue  # settled; the queue will catch up
                transaction = self.backend.post_trusted_answer(
                    auth, s.price_trusted, commitment_a, commitment_b, s.trusted_hash, s.trusted_sig
                )
            except SettlementError as error:
                _LOG.critical("postTrustedAnswer for job %s cannot be built: %s", job.job_key, error)
                continue
            entry: dict[str, Any] = {"job_key": job.job_key, "deadline": deadline, "batch": None}
            if transaction is not None:
                entry["batch"] = self.db.add_batch(
                    0, transaction.to_json() | {"purpose": "post_trusted_answer", "job_key": job.job_key, "deadline": deadline},
                    False,
                )  # fmt: skip
                entry["transaction"] = transaction.to_json()
                _LOG.critical(
                    "SEND NOW: postTrustedAnswer for job %s must be included within %d s (before unix time %d); "
                    "unsigned transaction stored as batch %d",
                    job.job_key, deadline - now, deadline, entry["batch"],
                )  # fmt: skip
            self.db.mark_posted(job.job_key)
            out.append(entry)
        return out

    def watch_in_thread(self, interval: float = 30.0) -> threading.Event:
        """Flushes every `interval` seconds in a daemon thread, so that jobs settle and trusted answers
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
        live = [job for job in due if job.expiry > now]
        if expired:
            self.db.mark([job.job_key for job in expired], "rejected", reason="EXPIRED")
            self._refund(expired)
        if not live:
            return {"submitted": 0, "settled": 0, "rejected": len(expired), "batch": None}
        settlements = [Settlement.from_json(job.settlement) for job in live]
        try:
            if isinstance(self.backend, ChainSettlement):
                # One transaction for the operator: vouchers not yet redeemed, then the jobs.
                result = self.backend.submit(settlements, False, pulls=self._pending_vouchers())
            else:
                result = self.backend.submit(settlements, False)
        except SettlementError as error:
            # Jobs that pass alone but not together (one caller's credit): leave them queued for the operator.
            return {"submitted": len(live), "settled": 0, "rejected": len(expired), "batch": None, "error": str(error)}
        by_key = {job.job_key: job for job in live}
        batch_id = self.db.add_batch(
            len(result.settled), result.transaction.to_json() if result.transaction else None, result.final
        )
        settled_keys = [to_hex(event.job_key) for event in result.settled]
        self.db.mark(settled_keys, "settled" if result.final else "simulated", batch_id=batch_id)
        for rejected in result.rejected:
            self.db.mark([to_hex(rejected.job_key)], "rejected", reason=rejected.reason.name)
        self._refund([by_key[to_hex(r.job_key)] for r in result.rejected])
        if result.final:
            self._tell_providers(settled_keys)
        return {
            "submitted": len(live), "settled": len(result.settled) if result.final else 0,
            "simulated": 0 if result.final else len(result.settled), "rejected": len(result.rejected) + len(expired),
            "batch": batch_id, "transaction": result.transaction.to_json() if result.transaction else None,
        }  # fmt: skip

    def _pending_vouchers(self) -> list[tuple[ChannelDescriptor, int, bytes]]:
        """Vouchers taken whose own `pull` transaction no operator has recorded as sent."""
        vouchers = []
        for batch in self.db.batches(unsent_only=True):
            voucher = (batch["transaction"] or {}).get("voucher")
            if voucher:
                fields = [from_hex(v) for v in voucher["descriptor"]]
                vouchers.append((ChannelDescriptor(*fields), int(voucher["cumulative_amount"]), from_hex(voucher["signature"])))
        return vouchers

    def _refund(self, jobs: Sequence[Any]) -> None:
        """A custodial job that was debited and then not settled gets its charge back."""
        for job in jobs:
            if job.key_id is not None and job.charged > 0:
                self.store.credit(job.key_id, job.charged, f"refund:{job.receipt_id}")

    def _tell_providers(self, job_keys: Sequence[str]) -> None:
        rows = {row.address: row for row in self.db.providers()}

        def tell(job_key: str) -> None:
            settlement = self.db.job_settlement(job_key)
            if settlement is None:
                return
            auth = settlement["auth"]
            for name in ("provider_a", "provider_b", "trusted_provider"):
                row = rows.get(auth[name])
                if row is not None:
                    self._client(row.endpoint, row.access_token).settled(from_hex(job_key, 32))

        list(self._pool.map(tell, job_keys))

    def confirm(self, batch_id: int, tx_hash: str, find: Callable[[JobAuthorization], JobSettled | None]) -> dict[str, int]:
        """An operator sent a batch: record its transaction hash and mark as settled every job whose
        `JobSettled` event `find` reads back from the chain and that equals what was simulated."""
        if not (tx_hash.startswith("0x") and len(tx_hash) == 66):
            raise ValueError("tx_hash must be a 32-byte hex string")
        confirmed, missing = [], 0
        for job_key in self.db.set_batch_hash(batch_id, tx_hash):
            stored = self.db.job_settlement(job_key)
            if stored is None:
                continue
            settlement = Settlement.from_json(stored)
            event = find(settlement.auth)
            if event is not None and event == expected_event(settlement, self.backend.fee_bps()):
                confirmed.append(job_key)
            else:
                missing += 1
        self.db.mark(confirmed, "settled", batch_id=batch_id)
        self._tell_providers(confirmed)
        return {"confirmed": len(confirmed), "not_found": missing}
