"""The HTTP API. `uvicorn vw_service.app:app` builds the app from the process environment on first use.

No `from __future__ import annotations` here: FastAPI has to resolve the dependency aliases that are
defined inside `create_app`, which only works when annotations are evaluated where they are written.
"""

import hmac
import logging
import os
import random
import secrets
import threading
import time
from collections.abc import Callable
from typing import Annotated, Any, TypeVar

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from vw_client.canonical import canonical
from vw_client.settlement import to_hex

from . import __version__
from .accounts import Accounts, add_account_routes
from .agent_runs import RunTerms, check_step_in, reserve_in
from .answer_jobs import AnswerJobs, Outcome, Retry
from .backing import BackingWatch
from .benchmarks import ACCESS_TOKEN_PREFIX, BenchmarkSetup, add_benchmark_routes, data_cipher_from_env, setup_from_env
from .billing import Billing, Hold
from .chat import ChatMarket, add_chat_routes
from .checked import CheckedRun, MarketRunner, PipelineRunner, Runner
from .config import (
    EDGE_KEY_ENV,
    TASK_CLASS_PATTERN,
    ConfigError,
    Settings,
    micro_to_usd_str,
    nano_to_usd,
    public_pricing,
)
from .credit_lock import CreditLock
from .dashboard import add_dashboard_routes
from .db import Connection
from .discovery import FULL_DOCUMENT, HOMEPAGE, PaymentInfo, install_discovery
from .errors import ApiError, error_body
from .evaluations import EvalItem, item_reservation, new_evaluation_id, run_evaluation
from .evidence import Checks
from .instances import Instances
from .logs import configure, log
from .mailer import Mailer, mailer_from
from .market_api import MarketRuntime, add_market_routes, build_market
from .mpp_gateway import MppGateway, add_payment_routes
from .mpp_refunds import Refunder
from .oauth import add_oauth_routes, providers_from
from .pipeline import JobReport, Pipeline
from .providers import LiveProviders, Providers, ProvidersUnavailable, RecordedProviders
from .sessions import COOKIE as SESSION_COOKIE
from .sessions import Sessions, add_session_routes, origin_of
from .shadow import ShadowQueue, ShadowStore, add_shadow_routes
from .store import DAY, MONTH, KeyRow, Store, subject_for_ip, trial_left, window_bounds
from .subset import Subset
from .token_vault import TokenCipher

logger = logging.getLogger("vw_service")
MINUTE = 60


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)
    max_price: int | None = Field(default=None, gt=0, description="most the caller will pay, integer micro-dollars")


class EvalItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    expected: str = Field(min_length=1)


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[EvalItemIn]
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)


class LedgerEntryOut(BaseModel):
    kind: str = Field(description="credit or debit")
    amount: int = Field(description="signed micro-dollars")
    reference: str
    created_at: int
    funding: str | None = Field(description="trial or paid for granted credit; null for a debit or money given back")
    trial: int = Field(description="the signed part that moved trial credit")
    source: str | None = Field(description="for money given back: the debit it gives back")


class LedgerOut(BaseModel):
    balance: int
    trial: int
    paid: int
    unit: str
    entries: list[LedgerEntryOut]


READY_ANYWAY_SECONDS = 90
FLUSH_LEASE_SECONDS = 120
HEALTH_PATHS = ("/healthz", "/readyz")  # the platform asks these from inside, not through the CDN


class Envelope:
    """Outermost ASGI layer: request id, body size limit, one JSON log line per request (no bodies). It also
    tells whether the CDN sent the request (`request.state.edge`) and, with `edge_required`, refuses the rest."""

    def __init__(
        self, app: ASGIApp, max_body_bytes: int, edge_secret: str = "", edge_required: bool = False,
        path_limits: dict[str, int] | None = None,
    ) -> None:  # fmt: skip
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.path_limits = path_limits or {}  # paths whose bodies may be longer than the rest
        self.edge_secret, self.edge_required = edge_secret.encode(), edge_required

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = secrets.token_hex(8)
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.monotonic()
        status = 0
        headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in scope["headers"]}
        length = headers.get("content-length")
        sent = headers.get("x-impolite-edge", "").encode("latin-1")
        edge = bool(self.edge_secret) and hmac.compare_digest(sent, self.edge_secret)
        scope["state"]["edge"] = edge

        async def tagged_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                message.setdefault("headers", []).append((b"x-request-id", request_id.encode()))
            await send(message)

        refusal: tuple[int, str, str] | None = None
        if scope["method"] in ("POST", "PUT", "PATCH"):
            if length is None or not length.isdigit():
                refusal = (411, "length_required", "send a Content-Length header; chunked bodies are not accepted")
            elif int(length) > (most := self.path_limits.get(scope["path"], self.max_body_bytes)):
                refusal = (413, "body_too_large", f"request body is limited to {most} bytes")
        if self.edge_required and not edge and scope["path"] not in HEALTH_PATHS:
            refusal = (403, "wrong_address", "call the API at its public address")
        if refusal is not None:
            response = JSONResponse(error_body(refusal[1], refusal[2]), status_code=refusal[0])
            await response(scope, receive, tagged_send)
        else:
            await self.app(scope, receive, tagged_send)
        log(
            logger,
            "request",
            request_id=request_id,
            method=scope["method"],
            path=scope["path"],
            status=status,
            body_bytes=int(length) if length and length.isdigit() else 0,
            ms=round((time.monotonic() - started) * 1000, 1),
        )


def build_providers(settings: Settings, store: Store) -> tuple[Providers | None, str]:
    """(providers, reason they are unavailable). Live mode is only ever built when explicitly configured."""
    if settings.mode == "live":
        assert settings.live is not None  # Settings refuses live mode without it

        class _Meter:
            def spent_today(self, bucket: str) -> int:
                return store.spend_today(bucket)

            def add(self, bucket: str, nano: int) -> None:
                store.spend_add(bucket, nano)

        return LiveProviders(settings.live, _Meter()), ""
    try:
        return RecordedProviders.load(low_cost_models=settings.recorded_low_cost_models or None), ""
    except ProvidersUnavailable as error:
        return None, str(error)


_DEFAULT: Any = object()


Handler = TypeVar("Handler", bound=Callable[..., Any])


def refunder_for(settings: Settings, gateway: MppGateway | None, market: MarketRuntime | None, store: Store) -> Refunder | None:
    """The refund sender, with `VW_MPP_AUTO_REFUND=1`. It signs with the custodial caller key, so it needs market
    mode with that key, and the key must own `VW_MPP_RECIPIENT` (checked by `Refunder`)."""
    if gateway is None or not settings.mpp.auto_refund:
        return None
    if market is None or market.custodial is None or settings.market is None:
        raise ConfigError("VW_MPP_AUTO_REFUND needs market mode with a custodial caller key (VW_MARKET_CUSTODIAL_KMS_KEY)")
    from vw_client.settlement_backend import http_rpc

    return Refunder(settings.mpp, settings.market, gateway.ledger, store.database, http_rpc(settings.mpp.rpc_url), market.custodial)


def create_app(
    settings: Settings | None = None,
    *,
    providers: Providers | None = _DEFAULT,
    rng: random.Random | None = None,
    market: MarketRuntime | None = None,
    store: Store | None = None,
    benchmark: BenchmarkSetup | None = _DEFAULT,
    payments: MppGateway | None = _DEFAULT,
    mailer: Mailer | None = None,
    data_cipher: TokenCipher | None = _DEFAULT,
    runner: Runner | None = None,
    refunds: Refunder | None = _DEFAULT,
    oauth_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """`providers`, `rng`, `market`, `store`, `benchmark`, `payments`, `mailer`, `data_cipher`, `runner` and
    `oauth_transport` are injection points for tests; by default all follow `settings`."""
    configure()
    settings = settings or Settings.from_env(os.environ)
    store = store or Store(settings.database)
    store.fail_interrupted_evaluations()
    reason = ""
    in_market = settings.mode == "market"
    if in_market:
        # Market mode has no model providers of its own: answers come from registered providers.
        providers, reason = None, "market mode: answers come from registered providers"
        if market is None:
            market = build_market(settings, store, rng)
            if settings.market is not None and settings.market.watch_seconds > 0:
                # Jobs must settle, and trusted answers be posted, before their deadlines even when no request arrives.
                market.relayer.watch_in_thread(settings.market.watch_seconds)
            if market.sender is not None and settings.market is not None:
                market.sender.watch_in_thread(settings.market.send_seconds)
    elif providers is _DEFAULT:
        providers, reason = build_providers(settings, store)
    pipeline = Pipeline(settings, store, providers, reason, rng)
    log(
        logger, "startup", mode=settings.mode, providers_ready=providers is not None, database=store.kind,
        version=__version__,
    )  # fmt: skip

    app = FastAPI(title="Impolite API", version=__version__, openapi_url=FULL_DOCUMENT)
    app.state.settings = settings
    app.state.store = store
    app.state.pipeline = pipeline
    if settings.cors_origins:
        # Only the listed frontend origins, and credentials (the session cookie) only for them: an unlisted
        # origin gets no CORS headers, so a browser lets it read nothing.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-CSRF-Token"],
        )
    edge_secret = os.environ.get(EDGE_KEY_ENV, "").strip()
    if settings.edge_required and len(edge_secret) < 32:
        raise ConfigError(f"VW_EDGE_REQUIRED needs {EDGE_KEY_ENV}, at least 32 characters")
    app.add_middleware(
        Envelope, max_body_bytes=settings.max_body_bytes, edge_secret=edge_secret, edge_required=settings.edge_required,
        path_limits={"/v1/chat/completions": settings.chat.max_body_bytes} if settings.chat.enabled else None,
    )

    # ---- accounts, billing, shadow jobs ------------------------------------------------------
    # The data key seals benchmark reports, shadow job content and account addresses.
    if data_cipher is _DEFAULT:
        data_cipher = benchmark.cipher if isinstance(benchmark, BenchmarkSetup) else data_cipher_from_env(settings.benchmark)
    mailer = mailer or mailer_from(settings.signup)
    billing = Billing(settings.billing, settings.signup, store, mailer)
    accounts = Accounts(settings.signup, store, mailer, data_cipher)
    own_origins = tuple(origin_of(url) for url in (settings.signup.public_url, settings.signup.frontend_url) if url)
    sessions = Sessions(
        store, settings.signup.session_seconds, settings.signup.link_seconds, secure=True,
        allowed_origins=(*settings.cors_origins, *own_origins),
    )  # fmt: skip
    app.state.sessions = sessions
    # A deployment starts the new copy before it stops this one: each keeps its hands off the other's work.
    instances = Instances(store.database, store.now)
    instances.watch_in_thread()
    app.state.instances = instances
    shadows = ShadowStore(store, data_cipher, settings.shadow.retention_days, instances=instances)
    shadow_queue = ShadowQueue(settings.shadow)
    app.state.billing, app.state.accounts, app.state.shadows, app.state.shadow_queue = billing, accounts, shadows, shadow_queue
    app.state.mailer = mailer
    # Answers wait for their job at most `answer_wait_seconds`, then answer 202 with a URL to poll.
    answer_jobs = AnswerJobs(store, billing, settings.answer_wait_seconds)
    app.state.answer_jobs = answer_jobs
    gas = settings.billing.gas_nano_per_job

    def runner_for() -> Runner:
        if runner is not None:
            return runner
        if market is not None:
            return MarketRunner(market, settings, gas)
        return PipelineRunner(pipeline, gas)

    def origin_for(key: KeyRow, hold: Hold) -> str:
        """Market origin of a billed job: the operator's own keys, jobs paid wholly from trial credit (the
        operator's money), or third-party traffic."""
        if key.operator or (settings.market is not None and key.id in settings.market.operator_key_ids):
            return "operator"
        return "trial" if hold.trial >= hold.price else "third_party"

    if market is not None:
        # The hook gives a per-job-billed receipt its price back; for any other receipt it returns False and the
        # relayer refunds what the job charged. Set first: stranded refunds run only with the hook in place.
        market.relayer.refund_hook = billing.refund_rejected_in
        billing.already_rejected = market.relayer.db.price_due_in
        market.relayer.refunds_stranded = True
        market.relayer.flush_lease = lambda: instances.lease("settlement-flush", FLUSH_LEASE_SECONDS)
        market.relayer.flush_release = lambda: instances.release("settlement-flush")

    # ---- errors ------------------------------------------------------------------------

    # Paid POST operations that answer an empty request with their 402 (see market_api.empty_answer_request).
    paid_probes: dict[str, Callable[[Request], Response]] = {}

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, error: ApiError) -> JSONResponse:
        return JSONResponse(error.body(), status_code=error.status, headers=error.headers())

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, error: RequestValidationError) -> Response:
        probe = paid_probes.get(request.url.path) if request.method == "POST" else None
        unkeyed = request.headers.get("authorization", "Payment ").lower().startswith("payment ")
        # Exactly these two bodies: any other one that is not JSON fails before the per-address limit has run.
        if probe is not None and unkeyed and await request.body() in (b"", b"{}"):
            try:
                return await run_in_threadpool(probe, request)
            except ApiError as refused:
                return await _api_error(request, refused)
        # Field locations and messages only: the rejected input is never echoed or logged.
        fields = [{"field": ".".join(str(p) for p in e["loc"]), "problem": str(e["msg"])} for e in error.errors()]
        return JSONResponse(error_body("invalid_request", "the request is not valid", fields=fields), status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        return JSONResponse(error_body(code, str(error.detail)), status_code=error.status_code)

    @app.exception_handler(Exception)
    async def _crash(request: Request, error: Exception) -> JSONResponse:
        frame = error.__traceback__
        while frame is not None and frame.tb_next is not None:
            frame = frame.tb_next
        where = f"{frame.tb_frame.f_code.co_filename}:{frame.tb_lineno}" if frame is not None else ""
        log(logger, "internal_error", request_id=_request_id(request), error_type=type(error).__name__, where=where)
        return JSONResponse(
            error_body("internal_error", "internal error", request_id=_request_id(request)), status_code=500
        )

    # ---- request helpers ---------------------------------------------------------------

    def _request_id(request: Request) -> str:
        return str(getattr(request.state, "request_id", ""))

    def client_ip(request: Request) -> str:
        """The peer address, or the forwarded one only when configured as being behind a proxy."""
        if request.state.edge:
            # CloudFront writes "address:port" over whatever the client sent. The gateway behind it sees only the CDN.
            viewer = request.headers.get("cloudfront-viewer-address", "").strip().rpartition(":")[0].strip("[]")
            if viewer:
                return viewer
        if settings.client_ip_header:
            # The gateway sets it over whatever the client sent. A request without it did not pass the gateway.
            address = request.headers.get(settings.client_ip_header, "").strip()
            if address:
                return address
        if settings.behind_proxy:
            hops = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
            # Each trusted proxy appends the address it saw; anything left of that is client-supplied.
            trusted = settings.trusted_proxy_hops + (1 if request.state.edge else 0)
            if len(hops) >= trusted:
                return hops[-trusted]
        return request.client.host if request.client else "unknown"

    def _seconds_left(window: int) -> int:
        return window - store.now() % window

    def limit_ip(request: Request) -> str:
        subject = subject_for_ip(client_ip(request))
        if not store.window_hit("ip", subject, MINUTE, settings.rate_per_ip_per_minute):
            raise ApiError(
                429, "rate_limited", "too many requests from this address", retry_after=_seconds_left(MINUTE)
            )
        return subject

    def _key_from(request: Request) -> KeyRow | None:
        header = request.headers.get("authorization")
        if header is None:
            return None
        scheme, _, raw_key = header.partition(" ")
        if scheme.lower() == "payment":
            return None  # an MPP credential, not an API key: the paid routes verify it (mpp_gateway.py)
        key = store.find_key(raw_key.strip()) if scheme.lower() == "bearer" and raw_key.strip() else None
        if key is None:
            raise ApiError(401, "invalid_api_key", "the API key is not valid")
        request.state.key_id = key.id
        if not store.window_hit("key", str(key.id), MINUTE, settings.rate_per_key_per_minute):
            raise ApiError(429, "rate_limited", "too many requests for this key", retry_after=_seconds_left(MINUTE))
        return key

    def optional_key(request: Request, _: Annotated[str, Depends(limit_ip)]) -> KeyRow | None:
        return _key_from(request)

    def require_key(request: Request, _: Annotated[str, Depends(limit_ip)]) -> KeyRow:
        key = _key_from(request)
        if key is None:
            raise ApiError(401, "missing_api_key", "send the API key as 'Authorization: Bearer <key>'")
        return key

    def require_account(request: Request, subject: Annotated[str, Depends(limit_ip)]) -> KeyRow:
        """Account-scoped endpoints: an API key, or a signed-in session (whose account acts through its wallet
        key; a cookie-authenticated change must pass the CSRF check). Job endpoints never use this."""
        if request.headers.get("authorization"):
            return require_key(request, subject)
        key = sessions.principal(request)
        if key is None:
            raise ApiError(401, "missing_api_key", "send the API key as 'Authorization: Bearer <key>', or sign in")
        return key

    def optional_account(request: Request, subject: Annotated[str, Depends(limit_ip)]) -> KeyRow | None:
        if request.headers.get("authorization"):
            return _key_from(request)
        return sessions.principal(request)

    def require_benchmark_reader(request: Request, subject: Annotated[str, Depends(limit_ip)]) -> KeyRow | str:
        """For reading or deleting one benchmark only: an API key, or that benchmark's access token (returned
        as it was sent, for the route to compare with the hash on the benchmark's row). No other route uses
        this, so a token is an invalid API key everywhere else."""
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and value.strip().startswith(ACCESS_TOKEN_PREFIX):
            return value.strip()
        return require_account(request, subject)

    IpSubject = Annotated[str, Depends(limit_ip)]
    Key = Annotated[KeyRow, Depends(require_key)]
    MaybeKey = Annotated[KeyRow | None, Depends(optional_key)]
    Account = Annotated[KeyRow, Depends(require_account)]

    def check_prompt(prompt: str, field: str = "prompt") -> None:
        if len(prompt) > settings.max_prompt_chars:
            raise ApiError(
                422,
                "prompt_too_long",
                f"{field} is limited to {settings.max_prompt_chars} characters",
                chars=len(prompt),
                limit=settings.max_prompt_chars,
            )

    def trial_budget_or_429() -> None:
        if not pipeline.trial_budget_left():
            raise ApiError(
                429,
                "trial_budget_exhausted",
                "the shared trial budget for today is used up; get an API key and credit to keep going",
                retry_after=_seconds_left(DAY),
            )

    def take_trial_runs(subject: str, runs: int = 1) -> int:
        """Counts `runs` trial runs for this address, all or none, or raises 429. Returns the runs left
        this calendar month (UTC)."""
        limit = settings.trial_runs_per_ip_per_month
        if not store.window_hit("trial", subject, MONTH, limit, runs):
            left = max(0, limit - store.window_count("trial", subject, MONTH))
            raise ApiError(
                429,
                "trial_limit_reached",
                f"this address has {left} of its {limit} trial runs left this month and this request needs {runs}; "
                "get an API key and credit to keep going",
                retry_after=window_bounds(store.now(), MONTH)[1] - store.now(),
                limit=limit,
                runs_left=left,
                runs_needed=runs,
            )
        return limit - store.window_count("trial", subject, MONTH)

    def answer_body(report: JobReport) -> dict[str, Any]:
        baseline = report.trusted_baseline_nano
        return {
            "answer": report.answer,
            "status": report.status,
            "providers": [
                {"name": p.name, "role": p.role, "answered": p.answered, "matched_final": p.matched_final}
                for p in report.providers
            ],
            "charged": report.charged,
            "fee": report.fee,
            "receipt_id": report.receipt_id,
            "model_cost_usd": nano_to_usd(report.model_cost_nano),
            "baseline": {"trusted_model_cost_usd": None if baseline is None else nano_to_usd(baseline)},
            "billed": report.billed,
        }

    def log_job(request_id: str, report: JobReport, key_id: int | None) -> None:
        log(
            logger,
            "job",
            request_id=request_id,
            receipt_id=report.receipt_id,
            job_id=report.job_id,
            key_id=key_id,
            status=report.status,
            prompt_chars=report.prompt_chars,
            charged=report.charged if report.billed else 0,
            model_cost_nano=report.model_cost_nano,
        )

    def start_billed(
        key: KeyRow, prompt: str, task_class: str | None, kind: str = "answer", only: Subset | None = None,
        checks: Checks | None = None, retry: Retry | None = None, agent: RunTerms | None = None,
    ) -> tuple[Hold, Callable[[], CheckedRun], str]:
        """One answer billed per job, before it runs: checked, held and opened as an answer job in one step. Returns
        the hold, the job to run and the answer job's id; that job keeps the hold or gives it back with the result
        (answer_jobs.py)."""
        job_runner = runner_for()
        prepared, resolved = job_runner.prepare(prompt, task_class, key.id)
        opened: list[str] = []
        prior: tuple[bytes, ...] | None = None

        def open_job(con: Connection, hold: Hold) -> None:
            nonlocal prior
            if only is not None and hold.trial > 0:  # credit we gave away must not be steered to a chosen provider
                raise ApiError(402, "limits_need_paid_credit", "trial credit cannot choose its providers; add paid credit or pay per request")
            route = "agent" if agent else "answers"
            job = answer_jobs.open_in(con, route=route, key_id=key.id, hold=hold, retry=retry)
            if agent is not None:
                assert retry is not None
                prior = reserve_in(con, key.wallet_id, agent, job, retry.key, hold.price, resolved)
            opened.append(job)

        def check_job(con: Connection) -> None:
            answer_jobs.check_in(con, retry)
            if agent is not None and retry is not None:
                check_step_in(con, retry.key)

        hold = billing.hold(key, resolved, kind, first=check_job, then=open_job)

        def run() -> CheckedRun:
            return job_runner.run(prepared, prompt, resolved, key.id, kind=kind,
                origin=origin_for(key, hold), only=only, checks=checks,
                # The price is flat and the bids are not: a pair that asks more than the job brings in is not taken.
                pair_cap=hold.price, prior=prior,
            )

        return hold, run, opened[0]

    def metered(body: dict[str, Any], run: CheckedRun, hold: Hold) -> dict[str, Any]:
        """The customer's view of a job billed per job: what it was charged, never what it cost to run. Built
        before the hold is settled, so the balance shown counts a hold that is to be given back as given back."""
        price = hold.price if run.completed else 0
        shown = {k: v for k, v in body.items() if k not in ("fee", "flat_fee", "model_cost_usd", "baseline")}
        shown["providers"] = [{k: v for k, v in line.items() if k not in ("paid", "charged")} for line in body.get("providers", [])]
        current = store.get_key(hold.key_id)
        return shown | {
            "charged": price, "price": hold.price, "pricing": "per_job", "decided_by": run.decided_by,
            "balance": current.balance_micro + (0 if run.completed else hold.price) if current else None,
        }

    def start_session(account_id: int) -> tuple[Callable[[Any], None], dict[str, Any]]:
        cookie, session = sessions.start(account_id)
        return (lambda response: sessions.set_cookie(response, cookie)), {
            "csrf_token": session.csrf_token, "session_expires_at": session.expires_at,
        }

    add_account_routes(
        app, accounts=accounts, store=store, limit_ip=limit_ip, require_account=require_account, start_session=start_session,
        browser_origin=sessions.browser_origin,
    )
    if settings.signup.enabled:
        add_session_routes(
            app, sessions=sessions, accounts=accounts, store=store, limit_ip=limit_ip, link_base=settings.signup.frontend_url
        )
        add_oauth_routes(
            app, providers=providers_from(settings.signup), sessions=sessions, accounts=accounts, store=store, limit_ip=limit_ip,
            transport=oauth_transport,
        )  # fmt: skip
    add_shadow_routes(
        app, settings=settings.shadow, store=store, shadows=shadows, queue=shadow_queue, runner_for=runner_for,
        billing=billing, require_key=require_key, require_account=require_account, check_prompt=check_prompt,
        origin_for=origin_for,
    )  # fmt: skip

    def key_from_text(raw: str) -> KeyRow | None:
        return store.find_key(raw)

    add_dashboard_routes(
        app, store=store, shadows=shadows, recent=settings.shadow.recent_changed, require_account=require_account,
        limit_ip=limit_ip, key_from_text=key_from_text, session_cookie=SESSION_COOKIE, sessions=sessions,
    )  # fmt: skip

    # ---- routes ------------------------------------------------------------------------

    def route(method: str, path: str, **options: Any) -> Callable[[Handler], Handler]:
        """Registers a route of the recorded and live modes; market mode has its own (market_api.py)."""

        def register(handler: Handler) -> Handler:
            if not in_market:
                getattr(app, method)(path, **options)(handler)
            return handler

        return register

    def contract_terms() -> tuple[int, int, str]:
        assert market is not None
        backend = market.relayer.backend
        return backend.fee_bps(), backend.flat_fee(), f"read from the settlement contract {settings.market.settlement_address}"  # type: ignore[union-attr]

    gateway: MppGateway | None = (
        MppGateway.from_env(settings.mpp, store.database, store.now, os.environ) if payments is _DEFAULT else payments
    )
    app.state.payments = gateway
    paid_operations: dict[str, PaymentInfo] = {}
    benchmark_info = add_benchmark_routes(
        app, settings=settings.benchmark, database=store.database, clock=store.now,
        setup=setup_from_env(settings.benchmark) if benchmark is _DEFAULT else benchmark, require_key=require_account,
        max_input_chars=settings.max_prompt_chars, live_terms=contract_terms if market is not None else None,
        optional_key=optional_account, gateway=gateway, require_reader=require_benchmark_reader, paid_operations=paid_operations,
        account_keys=store.account_key_ids, instances=instances,
    )  # fmt: skip
    # Before the ledger's reconcile on the same timer: a paid run of a dead process is then a refund owed.
    answer_jobs.every_sweep(shadows.fail_interrupted)
    answer_jobs.every_sweep(app.state.benchmarks.fail_interrupted)
    add_payment_routes(app, gateway, limit_ip)
    if gateway is not None:
        # After the benchmark table exists: a paid run that a restart cut off, or that failed, is a refund owed.
        # Then on the answer jobs' timer, right after each sweep, so that a payment whose job lost its process
        # is found within minutes, not at the next start (mpp_gateway.PaymentLedger.reconcile).
        gateway.ledger.reconcile()
        answer_jobs.every_sweep(gateway.ledger.reconcile)
    refunder = refunds if refunds is not _DEFAULT else refunder_for(settings, gateway, market, store)
    app.state.refunds = refunder
    if refunder is not None:
        # Right after the reconcile on the same timer: owed refunds, those of interrupted purchases included,
        # are sent from what the database says, so nothing is lost at a restart (mpp_refunds.py).
        answer_jobs.every_sweep(refunder.run_once)
    if settings.market is not None and settings.market.renew_lock:
        if refunder is None or market is None or market.custodial is None or market.rpc is None:
            raise ConfigError("VW_MARKET_RENEW_LOCK needs the chain backend and VW_MPP_AUTO_REFUND")
        backend, token, custodial = market.relayer.backend, market.relayer.market.token, market.custodial
        credit_lock = CreditLock(
            settings.market, custodial, refunder, market.rpc, lambda: backend.locked_until(token, custodial.address)
        )  # fmt: skip
        answer_jobs.every_sweep(credit_lock.run_once)
    if market is not None and market.custodial is not None and settings.billing.per_job:
        # Paid credit is spent on the custodial caller's jobs: say so when more is held than it can fund (backing.py).
        caller, jobs, chain, market_token = market.custodial.address, market.relayer.db, market.relayer.backend, market.relayer.market.token
        backing = BackingWatch(store, lambda: chain.credit_of(market_token, caller), lambda: jobs.open_budget(to_hex(caller)))
        answer_jobs.every_sweep(backing.run_once)
    if benchmark is _DEFAULT and settings.benchmark.purge_seconds > 0:
        # Retention must hold on an idle service too: expired reports go on a timer, like the market's watcher.
        app.state.benchmarks.watch_in_thread(settings.benchmark.purge_seconds)
    chat_market: ChatMarket | None = None
    if market is not None and settings.chat.enabled:
        chat_market = ChatMarket(settings, store, market.relayer, after_debit=billing.after_debit)
        add_chat_routes(app, chat_market, require_key, limit_ip)
        answer_jobs.every_sweep(chat_market.sweep)
    app.state.chat = chat_market
    if market is not None:
        add_market_routes(
            app, chat_info=chat_market.describe if chat_market is not None else None, settings=settings, store=store, runtime=market, limit_ip=limit_ip, optional_key=optional_key,
            check_prompt=check_prompt, take_trial_runs=take_trial_runs, request_id=_request_id,
            benchmark_info=benchmark_info, gateway=gateway, paid_operations=paid_operations, paid_probes=paid_probes,
            billed=start_billed if settings.billing.per_job else None, metered=metered, answer_jobs=answer_jobs,
        )  # fmt: skip

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        """200 only while the database answers, so a platform health check sees a lost database."""
        reachable = store.ping()
        body = {
            "status": "ok" if reachable else "database_unreachable",
            "version": __version__,
            "mode": settings.mode,
            "providers_ready": providers is not None,
            "database": store.kind,
        }
        return JSONResponse(body, status_code=200 if reachable else 503)

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> Response:
        """The bare address: a person gets the documentation, a program a list of where things are."""
        headers = {"Vary": "Accept", "Cache-Control": "public, max-age=300"}
        if "text/html" in request.headers.get("accept", ""):
            return RedirectResponse(HOMEPAGE, status_code=302, headers=headers)
        links = {"documentation": HOMEPAGE, "openapi": "/openapi.json", "info": "/v1/info", "health": "/healthz"}
        return JSONResponse({"name": app.title, "version": __version__, **links}, headers=headers)

    started, ready = time.monotonic(), threading.Event()

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        """What a deployment waits for before it stops the old copy: the database answers and, in market mode,
        the providers have quoted once. After `READY_ANYWAY_SECONDS` a service without quotes counts as ready:
        providers that are down must not stop a deployment, and once ready this never asks them again."""
        if not ready.is_set():
            try:
                if market is not None:
                    market.relayer.worst_case(settings.task_classes[0])
                ready.set()
            except Exception as error:  # noqa: BLE001 - whatever is missing, the answer is "not yet"
                if time.monotonic() - started < READY_ANYWAY_SECONDS:
                    return JSONResponse({"status": "starting", "waiting_for": type(error).__name__}, status_code=503)
                ready.set()
        reachable = store.ping()
        return JSONResponse({"status": "ready" if reachable else "database_unreachable"}, status_code=200 if reachable else 503)

    @route("get", "/v1/info")
    def info(_: IpSubject) -> dict[str, Any]:
        """What an onboarding page needs to describe the service: mode, placeholder prices, limits."""
        pricing = settings.pricing
        return {
            "mode": settings.mode,
            "providers_ready": providers is not None,
            "low_cost_models": list(providers.low_cost_models) if providers else [],
            "trusted_model": providers.trusted_model if providers else None,
            "task_classes": list(settings.task_classes),
            "pairing": settings.pairing,
            "pricing": {
                "unit": "micro-dollars (1 USD = 1000000)",
                "placeholder": True,
                "low_cost_price": pricing.low_cost_price,
                "trusted_price": pricing.trusted_price,
                "fee_bps": pricing.fee_bps,
                "required_budget": pricing.required_budget,
            },
            "limits": {
                "max_prompt_chars": settings.max_prompt_chars,
                "eval_max_items": settings.eval_max_items,
                "trial_eval_max_items": settings.trial_eval_max_items,
                "trial_runs_per_ip_per_month": settings.trial_runs_per_ip_per_month,
                "trial_daily_spend_cap_usd": nano_to_usd(settings.trial_daily_spend_cap_nano),
            },
            "benchmark": benchmark_info(),
            "mpp": gateway.describe() if gateway is not None else None,
            "public_pricing": public_pricing(settings),
        }

    @route("get", "/v1/examples")
    def examples(
        _: IpSubject,
        limit: Annotated[int, Query(ge=1, le=50)] = 6,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, Any]:
        found = providers.examples(limit, offset) if providers is not None else []
        total = len(providers) if isinstance(providers, RecordedProviders) else 0
        return {
            "mode": settings.mode,
            "total": total,
            "examples": [
                {"id": e.id, "task_class": e.task_type, "prompt": e.prompt, "expected": e.expected} for e in found
            ],
        }

    @app.get("/v1/answers/{answer_id}", responses={202: {"description": "The job is still running"}})
    def poll_answer(answer_id: str, key: MaybeKey) -> Response:
        """An answer that was still running when its request answered 202: 202 again while it runs, then the
        status and body the request would have returned. A job sent with an API key is shown only to a key of
        the same account; one sent without (a trial, a caller-signed or an MPP-paid job) to whoever has its id."""
        row = answer_jobs.get(answer_id)
        if row is None or (row.key_id is not None and (key is None or row.key_id not in store.account_key_ids(key.id))):
            raise ApiError(404, "not_found", "no such answer job")
        return answer_jobs.response(row)

    @route("post", "/v1/answers", responses={202: {"description": "Still running: poll `poll_url`"}})
    def answers(
        request: Request, body: AnswerRequest, key: Key,
        idempotency_key: Annotated[str | None, Header(description="keyed requests: send the same key with a retry and it is one job, charged once")] = None,
    ) -> Response:  # fmt: skip
        check_prompt(body.prompt)
        retry = Retry.of(idempotency_key, key.wallet_id, body)
        return answer_jobs.once(retry, lambda: new_answer(request, body, key, retry))

    def new_answer(request: Request, body: AnswerRequest, key: KeyRow, retry: Retry | None) -> Response:
        request_id = _request_id(request)
        if settings.billing.per_job:
            hold, run_job, job_id = start_billed(key, body.prompt, body.task_class, retry=retry)

            def billed_work() -> Outcome:
                run = run_job()
                log_job(request_id, run.raw, key.id)
                return Outcome(200, metered(answer_body(run.raw), run, hold), run=run)

            return answer_jobs.submit(route="answers", key_id=key.id, work=billed_work, hold=hold, request_id=request_id, job_id=job_id)
        pipeline.task_class_for(body.task_class)
        calls = pipeline.begin(body.prompt, key.id)

        def work() -> Outcome:
            # The only route whose jobs add to the shared selection statistics.
            report = pipeline.run(calls, task_class=body.task_class, max_price=body.max_price, key_id=key.id, train=True)
            log_job(request_id, report, key.id)
            return Outcome(200, answer_body(report))

        return answer_jobs.submit(route="answers", key_id=key.id, work=work, request_id=request_id, retry=retry)

    @route("post", "/v1/try", responses={202: {"description": "Still running: poll `poll_url`"}})
    def try_it(request: Request, body: AnswerRequest, subject: IpSubject) -> Response:
        check_prompt(body.prompt)
        request_id = _request_id(request)

        def work() -> Outcome:
            with pipeline.lock:
                trial_budget_or_429()
                pipeline.task_class_for(body.task_class)
                calls = pipeline.begin(body.prompt)  # an unanswerable prompt does not use up a trial run
                pipeline.budget_for(body.max_price)
                runs_left = take_trial_runs(subject)
                try:
                    report = pipeline.run(calls, task_class=body.task_class, max_price=body.max_price, key_id=None)
                finally:
                    pipeline.book_trial_spend(calls)
            log_job(request_id, report, None)
            return Outcome(200, answer_body(report) | {"trial": trial_left(runs_left)})

        return answer_jobs.submit(route="try", key_id=None, work=work, request_id=request_id)

    @route("post", "/v1/evaluations", status_code=202)
    def create_evaluation(
        body: list[EvalItemIn] | EvaluationRequest, background: BackgroundTasks, key: MaybeKey, subject: IpSubject
    ) -> dict[str, Any]:
        raw_items = body if isinstance(body, list) else body.items
        task_class = None if isinstance(body, list) else body.task_class
        pipeline.task_class_for(task_class)
        # Without a key every item is one trial run, so an unkeyed upload is kept small.
        max_items = settings.eval_max_items if key is not None else settings.trial_eval_max_items
        if not 1 <= len(raw_items) <= max_items:
            raise ApiError(
                422,
                "bad_item_count",
                f"send between 1 and {max_items} items"
                + ("" if key is not None else f"; with an API key the limit is {settings.eval_max_items}"),
                items=len(raw_items),
                limit=max_items,
            )
        for index, item in enumerate(raw_items):
            check_prompt(item.prompt, f"items[{index}].prompt")
            if len(item.expected) > settings.max_expected_chars or not canonical(item.expected):
                raise ApiError(
                    422,
                    "bad_expected",
                    f"items[{index}].expected must be a non-empty answer of at most "
                    f"{settings.max_expected_chars} characters",
                )
        items = [EvalItem(item.prompt, item.expected) for item in raw_items]
        with pipeline.lock:
            answerable: list[EvalItem] = []
            refusal: ApiError | None = None
            for entry in items:
                try:
                    pipeline.begin(entry.prompt)
                    answerable.append(entry)
                except ApiError as error:
                    refusal = error
            if not answerable and refusal is not None:
                raise refusal
            if key is None:
                trial_budget_or_429()
                # One trial run per item, all or none: the upload is refused if the address has too few left.
                take_trial_runs(subject, len(answerable))
            else:
                # Worst case for the whole upload: every job's budget plus, on metered providers, the baselines.
                pipeline.check_funds(key.id, sum(item_reservation(pipeline, entry.prompt) for entry in answerable))
            evaluation_id = new_evaluation_id()
            store.create_evaluation(evaluation_id, None if key is None else key.id, len(items))
        background.add_task(
            run_evaluation,
            pipeline,
            evaluation_id,
            items,
            task_class=task_class,
            key_id=None if key is None else key.id,
        )
        log(logger, "evaluation_queued", evaluation_id=evaluation_id, items=len(items), key_id=key.id if key else None)
        return {
            "id": evaluation_id,
            "status": "queued",
            "items_total": len(items),
            "answerable": len(answerable),
            "status_url": f"/v1/evaluations/{evaluation_id}",
        }

    def _owned(owner: int | None, key: KeyRow | None, what: str) -> None:
        """Records made with a key are only shown to that key. Trial records are reachable by their random id."""
        if owner is not None and (key is None or key.id != owner):
            raise ApiError(404, "not_found", f"no such {what}")

    @app.get("/v1/evaluations/{evaluation_id}")
    def get_evaluation(evaluation_id: str, key: MaybeKey) -> dict[str, Any]:
        row = store.get_evaluation(evaluation_id)
        if row is None:
            raise ApiError(404, "not_found", "no such evaluation")
        _owned(row.key_id, key, "evaluation")
        result = row.result or {}
        return {
            "id": row.id,
            "status": row.status,
            "items_total": row.items_total,
            "items_done": row.items_done,
            "created_at": row.created_at,
            "finished_at": row.finished_at,
            "error": row.error,
            "summary": result.get("summary"),
            "rows": result.get("rows"),
        }

    @app.get("/v1/receipts/{receipt_id}")
    def get_receipt(receipt_id: str, key: MaybeKey) -> dict[str, Any]:
        found = store.get_receipt(receipt_id)
        if found is None:
            raise ApiError(404, "not_found", "no such receipt")
        _owned(found[0], key, "receipt")
        with store.database.begin(False) as con:
            priced = con.execute("SELECT price_micro FROM job_costs WHERE receipt_id = ?", (receipt_id,)).fetchone()
        if priced is not None:
            # Billed per job: the customer sees the price, not the execution cost.
            hidden = ("fee", "flat_fee", "model_cost_usd", "baseline", "budget", "refund", "caller")
            body = {k: v for k, v in found[1].items() if k not in hidden}
            body["providers"] = [{k: v for k, v in line.items() if k not in ("paid", "charged", "upstream")} for line in body.get("providers", [])]
            return body | {"charged": int(priced[0]), "pricing": "per_job"}
        if market is not None:
            # What proves the receipt on-chain: job keys, channel, settlement batch and transaction, upstream payments.
            # For a job paid with an MPP credential: that payment, and any refund owed for it.
            payment = gateway.ledger.by_receipt(receipt_id) if gateway is not None else None
            return found[1] | {
                "proofs": market.relayer.db.proofs(receipt_id),
                "payment": payment.public() if payment else None,
            }
        return found[1]

    @app.get("/v1/ledger", response_model=LedgerOut)
    def ledger(key: Account, limit: Annotated[int, Query(ge=1, le=1000)] = 200) -> dict[str, Any]:
        """The account's credit ledger, newest first: grants (`funding` trial or paid), job debits, holds given
        back. API key or session."""
        current = store.get_key(key.id)
        assert current is not None
        entries = list(reversed(store.ledger_detail(key.id)))[:limit]
        return {
            "balance": current.balance_micro, "trial": current.trial_micro, "paid": current.paid_micro,
            "unit": "micro-dollars (1 USD = 1000000)", "entries": entries,
        }

    @app.get("/v1/account")
    def account(key: Account) -> dict[str, Any]:
        current = store.get_key(key.id)
        assert current is not None
        return {
            "key_id": current.id,
            "label": current.label,
            "created_at": current.created_at,
            "balance": current.balance_micro,
            "balance_usd": micro_to_usd_str(current.balance_micro),
            "unit": "micro-dollars (1 USD = 1000000)",
            "usage": store.usage(current.id),
            "account_id": current.account_id,
            "credit": {
                "trial": current.trial_micro,
                "paid": current.paid_micro,
                "granted": store.grants(current.id),
            },
            "pricing": {
                "billing": settings.billing.mode,
                "job_price": settings.billing.job_price_micro,
                "class_prices": dict(settings.billing.class_prices),
                "shadow_price": settings.billing.price(settings.task_classes[0], "shadow"),
                # This account's own price for every job and shadow job, in place of the prices above.
                "account_price": current.price_micro,
            },
        }

    keyed = (require_key, require_account, require_benchmark_reader, optional_account)
    install_discovery(app, paid_operations, ["ai", "compute"] if in_market else ["ai"], keyed)
    return app


def __getattr__(name: str) -> Any:
    """Lazy `app`, so importing this module (tests, the admin CLI) opens no database and loads no data."""
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(name)
