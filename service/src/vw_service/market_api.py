"""The HTTP routes of market mode (`VW_MODE=market`), and how the market runtime is built.

No `from __future__ import annotations` here, for the same reason as in `app.py`.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from vw_client.caller import find_settlement
from vw_client.provider_protocol import PROTOCOL, Registration
from vw_client.settlement import (
    ASSUMPTIONS,
    JobAuthorization,
    Signer,
    authorization_typed_data,
    from_hex,
    to_hex,
)
from vw_client.settlement_backend import (
    RESERVE_ADDRESS,
    ChainSettlement,
    ChannelDescriptor,
    MemorySettlement,
    SettlementBackend,
    http_rpc,
)

from . import __version__
from .config import TASK_CLASS_PATTERN, ConfigError, MarketConfig, Settings
from .errors import ApiError
from .logs import log
from .market_store import MarketStore
from .relayer import MarketResult, MarketSettings, Relayer
from .store import DAY, KeyRow, Store
from .token_vault import TokenCipher, TokenKeyError

logger = logging.getLogger("vw_service")
TRIAL_BUCKET = "market_trial"
HEX_ADDRESS = r"^0x[0-9a-fA-F]{40}$"
HEX = r"^0x[0-9a-fA-F]*$"


@dataclass
class MarketRuntime:
    relayer: Relayer
    custodial: Signer | None  # the service-held caller key of the custodial path; never logged
    rpc: Callable[[str, list[Any]], Any] | None = None  # set with the chain backend


def build_market(settings: Settings, store: Store, rng: Any = None) -> MarketRuntime:
    """Builds the relayer from the settings. The chain backend can only simulate (see
    `vw_client.settlement_backend.ChainSettlement`); the memory backend is for local trials and
    settles nothing real."""
    config = settings.market
    assert config is not None
    address, token = from_hex(config.settlement_address, 20), from_hex(config.token, 20)
    raw_key = os.environ.get(config.custodial_key_env, "") if config.custodial_key_env else ""
    custodial = Signer(raw_key) if raw_key else None
    del raw_key
    rpc = None
    backend: SettlementBackend
    if config.backend == "chain":
        rpc = http_rpc(config.rpc_url)
        backend = ChainSettlement(rpc, address, custodial.address if custodial else bytes(20))
    else:
        memory = MemorySettlement(
            address=address, treasury=bytes.fromhex("fee0" * 10), fee_bps=config.memory_fee_bps, clock=time.time
        )
        memory.set_token_allowed(token)
        if custodial is not None:  # local trials only: credit that stands for a funded and locked channel
            memory.deposit(custodial.address, token, 10**12)
            memory.lock(custodial.address, token, int(time.time()) + 29 * DAY)
        backend = memory
    relayer = Relayer(
        settings=settings,
        market=market_settings(config),
        store=store,
        market_store=MarketStore(store.database, token_cipher=token_cipher(config)),
        backend=backend,
        rng=rng,
    )
    return MarketRuntime(relayer, custodial, rpc)


def token_cipher(config: MarketConfig, env: Mapping[str, str] | None = None) -> TokenCipher | None:
    """The key that encrypts provider access tokens at rest, from the environment variable the
    configuration names. With the chain backend the service refuses to start without it; the memory
    backend (local trials, tests) may run without, and then stores tokens as they are."""
    env = os.environ if env is None else env
    raw = env.get(config.token_key_env, "") if config.token_key_env else ""
    if not raw.strip():
        if config.backend == "chain":
            raise ConfigError(
                f"market mode refuses to start: {config.token_key_env or 'VW_MARKET_TOKEN_KEY'} is not set. It is the "
                "key that encrypts provider access tokens in the database: 64 hex digits (openssl rand -hex 32)"
            )
        return None
    try:
        return TokenCipher.from_text(raw)
    except TokenKeyError as error:
        raise ConfigError(f"market mode refuses to start: {config.token_key_env}: {error}") from None


def market_settings(config: MarketConfig) -> MarketSettings:
    return MarketSettings(
        token=from_hex(config.token, 20),
        reveal_window=config.reveal_window,
        max_fee_bps=config.max_fee_bps,
        cross_family=config.cross_family,
        ladder=config.ladder,
        auto_approve=config.auto_approve,
        allow_loopback_http=config.allow_loopback_http,
        operator_callers=frozenset(from_hex(caller, 20) for caller in config.operator_callers),
        flush_inline=config.flush_inline,
        post_margin=config.post_margin,
    )


class SignedAuthorization(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authorization: dict[str, Any]
    signature: str = Field(pattern=HEX, max_length=1026)


class VoucherIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payer: str = Field(pattern=HEX_ADDRESS)
    salt: str = Field(pattern=r"^0x[0-9a-fA-F]{64}$")
    authorized_signer: str = Field(default="0x" + "00" * 20, pattern=HEX_ADDRESS)
    expiring_nonce_hash: str = Field(default="0x" + "00" * 32, pattern=r"^0x[0-9a-fA-F]{64}$")
    cumulative_amount: str = Field(pattern=r"^[0-9]{1,30}$")
    signature: str = Field(pattern=HEX, max_length=1026)


class MarketAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)
    max_price: int | None = Field(default=None, gt=0, description="custodial path: the job's budget, base units")
    authorizations: list[SignedAuthorization] | None = Field(default=None, min_length=1, max_length=2)
    voucher: VoucherIn | None = None


class ProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)
    caller: str = Field(pattern=HEX_ADDRESS)
    budget: int = Field(gt=0)
    nonces: list[str] = Field(min_length=2, max_length=2, description="two unused nonces, decimal strings")


class RegistrationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(pattern=HEX_ADDRESS)
    endpoint: str = Field(min_length=8, max_length=200)
    task_classes: list[str] = Field(min_length=1, max_length=32)
    roles: list[str] = Field(min_length=1, max_length=2)
    family: str = Field(min_length=1, max_length=40)
    issued_at: str = Field(pattern=r"^[0-9]{1,12}$")
    signature: str = Field(pattern=HEX, max_length=1026)
    access_token: str = Field(default="", max_length=200, description="bearer token the relayer must send")


def add_market_routes(
    app: FastAPI,
    *,
    settings: Settings,
    store: Store,
    runtime: MarketRuntime,
    limit_ip: Callable[..., str],
    optional_key: Callable[..., KeyRow | None],
    check_prompt: Callable[[str], None],
    take_trial_runs: Callable[[str], int],
    request_id: Callable[[Request], str],
) -> None:
    config = settings.market
    assert config is not None
    relayer = runtime.relayer
    backend = relayer.backend
    domain = relayer.domain
    real = isinstance(backend, ChainSettlement)
    IpSubject = Annotated[str, Depends(limit_ip)]
    MaybeKey = Annotated[KeyRow | None, Depends(optional_key)]
    stats_cache: dict[str, Any] = {"at": 0.0, "body": None}
    stats_lock = threading.Lock()

    def task_class_of(requested: str | None) -> str:
        if requested is None:
            return settings.task_classes[0]
        if requested not in settings.task_classes:
            raise ApiError(400, "unknown_task_class", "that task class is not served", allowed=list(settings.task_classes))
        return requested

    def stats_body() -> dict[str, Any]:
        """Recomputed at most once per `stats_cache_seconds`, whoever asks."""
        with stats_lock:
            now = time.monotonic()
            if stats_cache["body"] is None or now - stats_cache["at"] >= config.stats_cache_seconds:
                stats_cache["body"] = {
                    "network": {"chain_id": domain.chain_id, "settlement": to_hex(domain.verifying_contract)},
                    # False with the in-memory backend: those jobs are local trials and settle nothing.
                    "real_settlement": real,
                    "unit": "base units of the settlement token (6 decimals)",
                    "origins": {
                        "third_party": "jobs paid for by callers other than the operator",
                        "trial": "free trial runs, paid for by the operator",
                        "operator": "the operator's own accounts: demo caller and measurement runs",
                    },
                    "note": "Upstream MPP payments are those reported by the operator's own wrapped providers.",
                    "windows": relayer.db.stats(),
                    "generated_at": store.now(),
                }
                stats_cache["at"] = now
            body: dict[str, Any] = stats_cache["body"]
            return body

    def answer_body(result: MarketResult, custody: str, billed: bool) -> dict[str, Any]:
        return {
            "answer": result.answer,
            "status": result.status,
            "task_class": result.task_class,
            "providers": [
                {k: line[k] for k in ("provider", "role", "answered", "matched_final", "paid")} for line in result.lines
            ],
            "charged": result.charged,
            "fee": result.event.fee if result.event else 0,
            "receipt_id": result.receipt_id,
            "billed": billed,
            "custody": custody,
            "settlement": {"status": result.settlement_status, **relayer.db.proofs(result.receipt_id)},
        }

    def log_job(request: Request, result: MarketResult, key_id: int | None, origin: str) -> None:
        log(
            logger, "market_job", request_id=request_id(request), receipt_id=result.receipt_id, key_id=key_id,
            origin=origin, status=result.status, settlement=result.settlement_status, charged=result.charged,
            jobs=len(result.attempts),
        )  # fmt: skip

    def payment_required() -> JSONResponse:
        """402 for a request that brought neither an API key nor signed authorizations. The challenge
        names what the market takes: a Tempo session (a channel) whose payee is the settlement contract."""
        from mpp import Challenge

        secret = os.environ.get("MPP_SECRET_KEY") or "vw-market-unkeyed-challenge"
        challenge = Challenge.create(
            secret_key=secret, realm="verified-work", method="tempo", intent="session",
            request={
                "amount": None, "currency": to_hex(relayer.market.token), "recipient": to_hex(domain.verifying_contract),
                "unitType": "request",
                "methodDetails": {"chainId": domain.chain_id, "escrow": to_hex(RESERVE_ADDRESS)},
            },
        )  # fmt: skip
        body = {
            "error": {
                "code": "payment_required",
                "message": "send an API key (custodial credit), or job authorizations signed by a caller whose "
                "channel credit is at the settlement contract (see POST /v1/jobs)",
                "settlement": to_hex(domain.verifying_contract),
                "chain_id": domain.chain_id,
                "token": to_hex(relayer.market.token),
                "propose": "/v1/jobs",
                "discovery": "/openapi.json",
            }
        }
        return JSONResponse(body, status_code=402, headers={"WWW-Authenticate": challenge.to_www_authenticate("verified-work")})

    # ---- public description ----------------------------------------------------------------

    @app.get("/v1/stats")
    def stats() -> JSONResponse:
        """Public, unauthenticated and cacheable: what the market has really done."""
        headers = {"Cache-Control": f"public, max-age={config.stats_cache_seconds}"}
        return JSONResponse(stats_body(), headers=headers)

    @app.get("/v1/info")
    def info(_: IpSubject) -> dict[str, Any]:
        providers = relayer.db.providers("approved")
        return {
            "mode": "market",
            "version": __version__,
            "chain_id": domain.chain_id,
            "settlement": to_hex(domain.verifying_contract),
            "token": to_hex(relayer.market.token),
            "fee_bps": backend.fee_bps(),
            "trusted_window_seconds": backend.trusted_window(),
            "task_classes": list(settings.task_classes),
            "provider_protocol": PROTOCOL,
            "providers": {
                "approved": len(providers),
                "low_cost": sum("low_cost" in p.roles for p in providers),
                "trusted": sum("trusted" in p.roles for p in providers),
                "wrapped": sum(p.kind == "wrapped" for p in providers),
                "independent": sum(p.kind == "independent" for p in providers),
            },
            "selection": {
                "pairing": "agreement",
                "cross_family": relayer.market.cross_family,
                "ladder": relayer.market.ladder,
            },
            "paths": {
                "custodial": runtime.custodial is not None,
                "custodial_caller": to_hex(runtime.custodial.address) if runtime.custodial else None,
                "non_custodial": True,
            },
            "charging": {
                "no_answer": "nothing is charged when a job ends with no answer",
                "pay_on_agreement": "a provider is paid only when its answer equals the final answer",
            },
            "limits": {
                "max_prompt_chars": settings.max_prompt_chars,
                "trial_runs_per_ip_per_day": settings.trial_runs_per_ip_per_day,
            },
            "stats": stats_body(),
        }

    @app.get("/v1/providers")
    def list_providers(_: IpSubject) -> dict[str, Any]:
        return {
            "providers": [
                {
                    "address": p.address, "task_classes": list(p.task_classes), "roles": list(p.roles),
                    "family": p.family, "kind": p.kind,
                }
                for p in relayer.db.providers("approved")
            ]
        }  # fmt: skip

    @app.post("/v1/providers", status_code=201)
    def register_provider(body: RegistrationIn, _: IpSubject) -> dict[str, Any]:
        """A provider announces itself: address, endpoint, task classes, roles and family, signed by
        the provider's key. An operator approves it before it is offered jobs."""
        try:
            registration = Registration.from_json(body.model_dump())
        except (KeyError, TypeError, ValueError):
            raise ApiError(400, "bad_registration", "the registration is malformed") from None
        row = relayer.register(registration)
        return {"address": row.address, "status": row.status, "kind": row.kind}

    # ---- jobs ------------------------------------------------------------------------------

    @app.post("/v1/jobs")
    def propose(body: ProposalRequest, _: IpSubject) -> dict[str, Any]:
        """Non-custodial path, step one: the relayer picks the pair and returns the job
        authorizations for the caller to check and sign. Nothing is reserved or charged."""
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        try:
            nonces = [int(n) for n in body.nonces]
        except ValueError:
            raise ApiError(400, "bad_nonce", "nonces are decimal strings") from None
        proposal = relayer.propose(from_hex(body.caller, 20), body.prompt, task_class, body.budget, nonces)
        return proposal.to_json() | {
            "domain": domain.typed_data_domain(),
            "typed_data": [authorization_typed_data(domain, auth) for auth in proposal.authorizations],
            "note": "sign every authorization; the second is used only if the middle provider matches neither answer",
        }

    @app.post("/v1/vouchers")
    def voucher(body: VoucherIn, _: IpSubject) -> dict[str, Any]:
        """Takes a channel voucher that funds a caller's credit at the settlement contract."""
        return relayer.accept_voucher(*_voucher(body))

    def _voucher(body: VoucherIn) -> tuple[ChannelDescriptor, int, bytes]:
        descriptor = ChannelDescriptor(
            from_hex(body.payer, 20), domain.verifying_contract, bytes(20), relayer.market.token,
            from_hex(body.salt, 32), from_hex(body.authorized_signer, 20), from_hex(body.expiring_nonce_hash, 32),
        )  # fmt: skip
        return descriptor, int(body.cumulative_amount), from_hex(body.signature)

    @app.post("/v1/answers", responses={402: {"description": "Payment required"}})
    def answers(request: Request, body: MarketAnswerRequest, key: MaybeKey) -> Any:
        """A verified answer. Two ways to pay: an API key (custodial: the service signs the job from
        an account it holds and debits the key's credit), or `authorizations` the caller signed itself
        (non-custodial: the contract charges the caller's own channel credit)."""
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        if body.authorizations is not None:
            try:
                signed = [
                    (JobAuthorization.from_json(item.authorization), from_hex(item.signature))
                    for item in body.authorizations
                ]
            except (KeyError, TypeError, ValueError):
                raise ApiError(400, "bad_authorizations", "an authorization is malformed") from None
            channel_id = None
            if body.voucher is not None:
                channel_id = relayer.accept_voucher(*_voucher(body.voucher))["channel_id"]
            result = relayer.answer_signed(body.prompt, task_class, signed, channel_id=channel_id)
            origin = "operator" if signed[0][0].caller in relayer.market.operator_callers else "third_party"
            log_job(request, result, None, origin)
            return answer_body(result, "non_custodial", False)
        if key is None:
            return payment_required()
        if runtime.custodial is None:
            raise ApiError(501, "custodial_path_off", "this service holds no caller account; sign the job yourself")
        origin = "operator" if key.id in config.operator_key_ids else "third_party"
        budget = body.max_price or relayer.worst_case(task_class)
        result = relayer.answer_custodial(
            runtime.custodial, body.prompt, task_class, budget, key_id=key.id, origin=origin, train=True
        )
        log_job(request, result, key.id, origin)
        return answer_body(result, "custodial", True)

    @app.post("/v1/try")
    def try_it(request: Request, body: MarketAnswerRequest, subject: IpSubject) -> dict[str, Any]:
        """A free trial run, paid for by the operator and counted as `trial`, never as customer traffic."""
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        if runtime.custodial is None:
            raise ApiError(501, "custodial_path_off", "trial runs need the service-held caller account")
        if store.spend_today(TRIAL_BUCKET) >= settings.trial_daily_spend_cap_nano:
            raise ApiError(429, "trial_budget_exhausted", "the shared trial budget for today is used up")
        budget = relayer.worst_case(task_class)
        runs_left = take_trial_runs(subject)
        result = relayer.answer_custodial(runtime.custodial, body.prompt, task_class, budget, key_id=None, origin="trial")
        store.spend_add(TRIAL_BUCKET, result.charged * 1_000)
        log_job(request, result, None, "trial")
        return answer_body(result, "custodial", False) | {"trial": {"runs_left_today": runs_left}}

    @app.post("/v1/evaluations", status_code=501)
    def evaluations_off(_: IpSubject) -> JSONResponse:
        body = {"error": {"code": "not_in_market_mode", "message": "evaluations run in recorded or live mode"}}
        return JSONResponse(body, status_code=501)

    # ---- discovery ---------------------------------------------------------------------------

    def openapi() -> dict[str, Any]:
        """OpenAPI 3.1 with MPP discovery metadata: `x-service-info` at the root and `x-payment-info`
        on the paid operation. The price is dynamic (it follows the providers' quotes), so no amount
        is posted; the 402 and `/v1/jobs` give the figure for a request."""
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, openapi_version="3.1.0", routes=app.routes)
        schema["x-service-info"] = {
            "categories": ["ai", "compute"],
            "docs": {
                "homepage": "https://github.com/impolitecompany/verified-work",
                "apiReference": "/openapi.json",
                "llms": "https://github.com/impolitecompany/verified-work/blob/main/service/README.md",
            },
        }
        operation = schema["paths"]["/v1/answers"]["post"]
        operation["x-payment-info"] = {
            "offers": [
                {
                    "method": "tempo",
                    "intent": "session",
                    "currency": to_hex(relayer.market.token),
                    "amount": None,
                    "description": "Channel whose payee is the WorkSettlement contract; charged per job by the "
                    "contract, only for answers that match the final answer. Nothing is charged for no answer.",
                }
            ],
            "network": f"eip155:{domain.chain_id}",
            "recipient": to_hex(domain.verifying_contract),
            "unitType": "request",
        }
        operation.setdefault("responses", {})["402"] = {"description": "Payment required"}
        app.openapi_schema = schema
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
    app.state.market = runtime


def confirm_batch(runtime: MarketRuntime, batch_id: int, tx_hash: str) -> dict[str, int]:
    """After an operator sent a batch: read each job's `JobSettled` event back from the chain."""
    if runtime.rpc is None:
        raise ValueError("confirming a batch needs the chain backend")
    rpc = runtime.rpc
    contract = runtime.relayer.domain.verifying_contract
    return runtime.relayer.confirm(batch_id, tx_hash, lambda auth: find_settlement(rpc, contract, auth))


__all__ = ["ASSUMPTIONS", "MarketRuntime", "add_market_routes", "build_market", "confirm_batch", "market_settings"]
