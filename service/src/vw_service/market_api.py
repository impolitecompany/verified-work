"""The HTTP routes of market mode (`VW_MODE=market`), and how the market runtime is built.

No `from __future__ import annotations` here, for the same reason as in `app.py`.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from vw_client.caller import SETTLEMENT_LOOKBACK_BLOCKS, find_settlement
from vw_client.canonical import keccak256
from vw_client.provider_protocol import PROTOCOL, JobRequest, Registration
from vw_client.settlement import (
    ASSUMPTIONS,
    JobAuthorization,
    JobSettled,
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
    RpcError,
    SettlementBackend,
    http_rpc,
)
from vw_client.signers import SignerError, distinct_roles, signer_for

from . import __version__
from .agent_runs import RunTerms, Status, resume_in, scope_of, status_in
from .answer_jobs import AnswerJobs, Outcome, Retry, outcome_of
from .config import TASK_CLASS_PATTERN, ConfigError, MarketConfig, Settings, public_pricing
from .discovery import PaymentInfo
from .errors import ApiError
from .evidence import Checks
from .logs import log
from .market_store import MarketStore
from .mpp_gateway import EMPTY_REQUEST, MppGateway, Paid, failed_after_payment, refund_notice
from .relayer import MarketResult, MarketSettings, Relayer
from .sender import Sender, SendRefused
from .store import DAY, KeyRow, Store, trial_left
from .subset import Subset
from .token_vault import TokenCipher, TokenKeyError

logger = logging.getLogger("vw_service")
TRIAL_BUCKET = "market_trial"
INFO_CACHE_SECONDS = 30  # how long a built /v1/info body is served before it is built again
INFO_STALE_SECONDS = 600  # an older body is still served this long, while a new one is built behind it
INFO_WARM_SECONDS = 300  # the timer renews a body nobody asked for lately, so that no visitor waits for one
HEX_ADDRESS = r"^0x[0-9a-fA-F]{40}$"
HEX = r"^0x[0-9a-fA-F]*$"


@dataclass
class MarketRuntime:
    relayer: Relayer
    custodial: Signer | None  # the service-held caller key of the custodial path; never logged
    rpc: Callable[[str, list[Any]], Any] | None = None  # set with the chain backend
    sender: Sender | None = None  # set with VW_MARKET_SEND=1: signs and submits the relayer's batches


def build_market(
    settings: Settings, store: Store, rng: Any = None, *, rpc: Any = None, kms_client: Callable[[], Any] | None = None
) -> MarketRuntime:
    """Builds the relayer from the settings. The chain backend can only simulate (see
    `vw_client.settlement_backend.ChainSettlement`); the memory backend is for local trials and
    settles nothing real."""
    config = settings.market
    assert config is not None
    address, token = from_hex(config.settlement_address, 20), from_hex(config.token, 20)
    # One key per role, each a local key or a key in AWS KMS (credentials from the default chain only).
    # There is no owner role: the contract owner's key is never given to the service.
    try:
        custodial = signer_for("custodial caller", os.environ, key_env=config.custodial_key_env, kms_key=config.custodial_kms_key, kms_client=kms_client)
        relayer_signer = (
            signer_for("relayer", os.environ, key_env=config.relayer_key_env, kms_key=config.relayer_kms_key, kms_client=kms_client)
            if config.send
            else None
        )
        distinct_roles({"custodial caller": custodial, "relayer": relayer_signer})
    except SignerError as error:
        raise ConfigError(f"refusing to start: {error}") from None
    if config.send and relayer_signer is None:
        raise ConfigError("VW_MARKET_SEND needs a relayer key: VW_MARKET_RELAYER_KMS_KEY, or a local key in VW_MARKET_RELAYER_KEY")
    backend: SettlementBackend
    if config.backend == "chain":
        rpc = rpc or http_rpc(config.rpc_url)
        simulate_from = relayer_signer or custodial
        backend = ChainSettlement(rpc, address, simulate_from.address if simulate_from else bytes(20), config.allowed_chains)
        backend.governance_cache_seconds = 60.0  # owner-set values; the contract checks them again at settlement
        if config.chain_id and backend.chain_id != config.chain_id:
            raise ConfigError(f"refusing to start: the node is on chain {backend.chain_id}, VW_MARKET_CHAIN_ID says {config.chain_id}")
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
    runtime = MarketRuntime(relayer, custodial, rpc)
    if config.send:
        assert relayer_signer is not None and rpc is not None
        try:
            runtime.sender = Sender(
                config, store.database, rpc, relayer_signer,
                batches=lambda: relayer.db.batches(unsent_only=True),
                confirm=lambda batch_id, tx_hash: confirm_batch(runtime, batch_id, tx_hash, requeue=True),
            )  # fmt: skip
        except SendRefused as refusal:
            raise ConfigError(f"refusing to start: {refusal}") from None
    return runtime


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
        trial_fanout=config.trial_fanout,
        max_fee_bps=config.max_fee_bps,
        cross_family=config.cross_family,
        ladder=config.ladder,
        auto_approve=config.auto_approve,
        allow_loopback_http=config.allow_loopback_http,
        local_provider_endpoints=config.local_provider_endpoints,
        operator_callers=frozenset(from_hex(caller, 20) for caller in config.operator_callers),
        flush_inline=config.flush_inline,
        post_margin=config.post_margin,
        release=config.release,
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


class ProviderLimits(BaseModel):
    """Who may bid. See subset.py."""

    model_config = ConfigDict(extra="forbid")
    size: list[Literal["small", "medium", "large"]] = Field(default=[], max_length=3, description="of the first two models")
    vendors: list[str] = Field(default=[], max_length=20, description="who made the first two models, e.g. openai, mistral")
    operators: list[str] = Field(default=[], max_length=20, description="who runs the first two models, as GET /v1/providers names them")
    direct: bool = Field(default=False, description="the first two only from operators that joined with their own key")
    privacy: Literal["no_retention", "attested"] | None = Field(
        default=None, description="for every model that may see the prompt, the judges included: written no-retention "
        "terms, or hardware attestation (which also counts as the first)",
    )  # fmt: skip

    def subset(self) -> Subset:
        return Subset(
            frozenset(self.size), frozenset(v.strip().lower() for v in self.vendors),
            frozenset(o.strip().lower() for o in self.operators), self.direct, self.privacy or "",
        )  # fmt: skip


def subset_of(limits: ProviderLimits | None) -> Subset | None:
    found = limits.subset() if limits is not None else Subset()
    return None if found == Subset() else found


class AnswerChecks(BaseModel):
    """Rules the final answer is checked against, for the record. See evidence.py."""

    model_config = ConfigDict(extra="forbid")
    one_of: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default=[], max_length=200, description="the answers that are allowed"
    )
    minimum: Decimal | None = Field(default=None, max_digits=40, decimal_places=20, description="the answer is a number, at least this")
    maximum: Decimal | None = Field(default=None, max_digits=40, decimal_places=20, description="the answer is a number, at most this")
    whole: bool = Field(default=False, description="the answer is a whole number")

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum is above maximum")
        return self


def checks_of(checks: AnswerChecks | None) -> Checks | None:
    return None if checks is None else Checks(tuple(checks.one_of), checks.minimum, checks.maximum, checks.whole)


class MarketAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)
    max_price: int | None = Field(default=None, gt=0, description="custodial path: the job's budget, base units")
    authorization: SignedAuthorization | None = Field(
        default=None, description="non-custodial path: the one job authorization, signed by the caller"
    )
    voucher: VoucherIn | None = None
    providers: ProviderLimits | None = Field(default=None, description="limits on who may bid for this job")
    checks: AnswerChecks | None = Field(
        default=None, description="rules to check the final answer against; the result is recorded in `evidence` and changes no payment"
    )


class AgentAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)
    providers: ProviderLimits | None = None
    checks: AnswerChecks | None = None
    run_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,96}$")
    limit_micro: int = Field(strict=True, gt=0, le=2**63 - 1)
    max_step_micro: int = Field(strict=True, gt=0, le=2**63 - 1)


class AgentResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pause_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,96}$", description="the interruption that was checked, from the run's status")


class SignedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issued_at: str = Field(pattern=r"^[0-9]{1,12}$", description="Unix seconds, close to now")
    signature: str = Field(pattern=HEX, max_length=1026)


class ProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    task_class: str | None = Field(default=None, pattern=TASK_CLASS_PATTERN)
    caller: str = Field(pattern=HEX_ADDRESS)
    budget: int = Field(gt=0)
    providers: ProviderLimits | None = Field(default=None, description="limits on who may bid for this job")
    nonce: str | None = Field(
        default=None, pattern=r"^[0-9]{1,78}$",
        description="an unused nonce, decimal. Leave it out: the relayer then takes the caller's next consecutive "
        "nonce, and consecutive nonces are what keeps settlement cheap (256 of them share one storage word)",
    )  # fmt: skip
    request: SignedRequest | None = Field(
        default=None,
        description="proof that the caller key is asking: its signature over the EIP-712 message "
        "JobRequest(caller, promptHash, taskClass, issuedAt) in the VerifiedWorkMarket domain. Each one is good "
        "for one proposal. Without it the proposal is written without asking the providers first",
    )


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
    benchmark_info: Callable[[], dict[str, Any]] | None = None,
    chat_info: Callable[[], dict[str, Any]] | None = None,
    gateway: MppGateway | None = None,
    paid_operations: dict[str, PaymentInfo] | None = None,
    paid_probes: dict[str, Callable[[Request], Response]] | None = None,
    billed: Callable[..., Any] | None = None,
    metered: Callable[..., dict[str, Any]] | None = None,
    answer_jobs: AnswerJobs | None = None,
) -> None:
    """`billed`, when keyed jobs are billed per job: checks and holds one job of the same custodial path and
    returns (hold, the job to run); `metered` shapes its answer for the customer. `answer_jobs` runs every
    answer under the deadline of `VW_ANSWER_WAIT_SECONDS` (answer_jobs.py)."""
    assert answer_jobs is not None
    jobs = answer_jobs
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
    trial_lock = threading.Lock()
    trials_running = [0]  # nano-dollars of budget of the trial runs under way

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
            "decided_by": result.decided_by,
            "task_class": result.task_class,
            "providers": [
                {k: line[k] for k in ("provider", "role", "answered", "matched_final", "paid")} for line in result.lines
            ],
            "evidence": result.evidence,
            "charged": result.charged,
            "fee": result.event.fee if result.event else 0,
            "flat_fee": result.event.flat_fee if result.event else 0,
            "receipt_id": result.receipt_id,
            "billed": billed,
            "custody": custody,
            "settlement": {"status": result.settlement_status, **relayer.db.proofs(result.receipt_id)},
        }

    def settlement_gas(flat_fee: int) -> int:
        """The gas of settling one job that the contract's flat fee does not already pay for, in base units:
        `VW_GAS_ESTIMATE_USD_PER_JOB` less the flat fee, never below zero. The flat fee exists to cover the
        relayer's settlement gas (contracts/README.md, 'Flat fee against gas'), so it is not charged twice."""
        return max(0, -(-settings.billing.gas_nano_per_job // 1_000) - flat_fee)

    def answer_price(task_class: str, only: Subset | None = None) -> int:
        """The escrow of one answer bought with an MPP credential, in base units of the token: what its 402
        challenge names. A charge is a fixed amount taken before the job runs, so it is the most the job can
        cost at the providers' current bids: every rung of the ladder with the caller's half of the percentage
        fee, the flat per-job fee (`worst_case`), and the settlement gas the flat fee does not cover. No margin.
        What the job does not use is refunded (`paid_answer`)."""
        assert gateway is not None
        return relayer.worst_case(task_class, only) + settlement_gas(backend.flat_fee())

    def pricing_terms() -> dict[str, str]:
        """How the amount of an answer's 402 relates to what is finally charged, for the problem body."""
        assert gateway is not None
        return {
            "model": "the winning provider bids, the protocol fees and any settlement gas",
            "amount": "an escrow: the most this answer can cost at the providers' current bids (every rung of the "
            "ladder, the contract's percentage and flat fee, and any settlement gas the flat fee does not cover)",
            "charged": "what the job actually cost: the bids of the providers the contract paid, the contract's fees "
            "on them, the flat fee and that gas share. An agreed job pays the two low-cost providers only",
            "rest": gateway.refund_how(),
            "receipt": "the answer's payment.cost and GET /v1/payments/{payment_id} show the breakdown and the refund",
        }

    def cost_of(result: MarketResult) -> tuple[int, dict[str, Any]]:
        """What a delivered job cost its MPP buyer, with the breakdown shown on the payment."""
        event = result.event
        gas = settlement_gas(event.flat_fee) if event is not None and result.charged > 0 else 0
        detail = {
            "charged_by_contract": str(result.charged),
            "providers": [
                {"provider": line["provider"], "role": line["role"], "paid": str(line["paid"])}
                for line in result.lines if line["paid"]
            ],
            "fee": str(event.fee if event else 0),
            "flat_fee": str(event.flat_fee if event else 0),
            "settlement_gas": str(gas),
            "decided_by": result.decided_by,
        }  # fmt: skip
        return result.charged + gas, detail

    def paid_answer(request: Request, body: MarketAnswerRequest, task_class: str) -> Response:
        """An answer paid for with an MPP credential, at market price. The payment is an escrow of the most the
        job can cost; the job's budget is that escrow less the settlement gas share, so the job can never cost
        more than was paid. Once delivered, the payment keeps what the job cost and the rest is a refund owed
        (sent by mpp_refunds.py when this service sends refunds). Custodial for the length of one job: the
        payment goes to the service's recipient account, and the job is signed and funded by the service's
        caller account. A job still running at the deadline is answered 202 with the payment's receipt; its
        result, delivered or refunded as below, is then polled."""
        assert gateway is not None
        if runtime.custodial is None:
            raise ApiError(501, "custodial_path_off", "this service holds no caller account; sign the job yourself")
        only = subset_of(body.providers)
        outcome = gateway.charge(
            request, product="answer", price=lambda: answer_price(task_class, only),
            description=f"One verified answer (task class {task_class}), at the job's cost; the rest is refunded",
            terms=pricing_terms(),
        )  # fmt: skip
        if not isinstance(outcome, Paid):
            return outcome
        paid = outcome
        origin = "operator" if from_hex(paid.payer, 20) in relayer.market.operator_callers else "third_party"
        rid = request_id(request)
        custodial = runtime.custodial

        def work() -> Outcome:
            assert gateway is not None
            try:
                # Never more than the escrow: the contract cannot charge beyond the budget it is given.
                budget = paid.row.amount - settlement_gas(backend.flat_fee())
                if budget <= 0:
                    raise ApiError(503, "price_unavailable", "the escrow does not cover the settlement gas")
                result = relayer.answer_custodial(custodial, body.prompt, task_class, budget, key_id=None, origin=origin, only=only, checks=checks_of(body.checks))
            except Exception as error:  # noqa: BLE001 - whatever stopped the job, the payment was taken: say what is owed
                code = error.code if isinstance(error, ApiError) else type(error).__name__
                row = gateway.owe_refund(paid, f"the job could not be run ({code})")
                log(logger, "market_job_failed_after_payment", request_id=rid, payment_id=row.payment_id, error=code)
                return outcome_of(failed_after_payment(paid, row, "job_failed_after_payment", "The job could not be run."))
            log_job(rid, result, None, origin)
            if result.answer is None:
                row = gateway.owe_refund(paid, "the job ended with no answer", result.receipt_id)
                content = answer_body(result, "custodial", False) | {"payment": row.public(), "notice": refund_notice(row)}
            else:
                cost, detail = cost_of(result)
                row = gateway.settle(paid, result.receipt_id, cost, detail)
                content = answer_body(result, "custodial", True) | {"payment": row.public()}
            return outcome_of(paid.receipt(JSONResponse(content)))

        return jobs.submit(
            route="answers", key_id=None, work=work, request_id=rid, pending=paid.receipt,
            pending_extra={"payment": paid.row.public()}, payment_id=paid.row.payment_id,
        )  # fmt: skip

    def log_job(rid: str, result: MarketResult, key_id: int | None, origin: str) -> None:
        log(
            logger, "market_job", request_id=rid, receipt_id=result.receipt_id, key_id=key_id,
            origin=origin, status=result.status, settlement=result.settlement_status, charged=result.charged,
            decided_by=result.decided_by,
        )  # fmt: skip

    def payment_required() -> JSONResponse:
        """402 for a request that brought neither an API key nor a signed authorization. The challenge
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
                "message": "send an API key (custodial credit), or a job authorization signed by a caller whose "
                "channel credit is at the settlement contract (see POST /v1/jobs)",
                "settlement": to_hex(domain.verifying_contract),
                "chain_id": domain.chain_id,
                "token": to_hex(relayer.market.token),
                "deposit_caps": relayer.deposit_limits(),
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

    info_cache: dict[str, Any] = {}
    info_lock = threading.Lock()

    @app.get("/v1/info")
    def info(_: IpSubject) -> dict[str, Any]:
        # Built at most once per INFO_CACHE_SECONDS: each build reads the chain several times, and the node it
        # reads is the one settlement depends on, so a burst of page loads must not become a burst of RPC calls.
        # A build can wait seconds for a quote, so a visitor gets the last body and the build runs behind it.
        body, age = info_cache.get("body"), time.monotonic() - info_cache.get("at", 0.0)
        if body is None or age >= INFO_STALE_SECONDS:
            with info_lock:
                if info_cache.get("body") is None or time.monotonic() - info_cache["at"] >= INFO_STALE_SECONDS:
                    info_cache.update(body=build_info(), at=time.monotonic())
                body = info_cache["body"]
        elif age >= INFO_CACHE_SECONDS:
            threading.Thread(target=renew_info, daemon=True, name="info").start()
        return dict(body)

    def renew_info(older_than: float | None = None) -> None:
        if not info_lock.acquire(blocking=False):
            return  # somebody is building it
        try:
            limit = INFO_CACHE_SECONDS if older_than is None else older_than
            if "at" not in info_cache or time.monotonic() - info_cache["at"] >= limit:
                info_cache.update(body=build_info(), at=time.monotonic())
        except Exception as error:  # noqa: BLE001 - the last body stands until INFO_STALE_SECONDS
            log(logger, "info_not_renewed", error_type=type(error).__name__)
        finally:
            info_lock.release()

    def keep_info_warm() -> None:
        renew_info(INFO_WARM_SECONDS)

    jobs.every_sweep(keep_info_warm)

    def build_info() -> dict[str, Any]:
        providers = relayer.db.providers("approved")
        return {
            "mode": "market",
            "version": __version__,
            "chain_id": domain.chain_id,
            "settlement": to_hex(domain.verifying_contract),
            "token": to_hex(relayer.market.token),
            "fee_bps": backend.fee_bps(),
            "flat_fee": backend.flat_fee(),
            "deposit_caps": relayer.deposit_limits(),
            "trusted_window_seconds": backend.trusted_window(),
            "task_classes": list(settings.task_classes),
            "provider_protocol": PROTOCOL,
            "providers": {
                "approved": len(providers),
                "low_cost": sum("low_cost" in p.roles for p in providers),
                "mid": sum("mid" in p.roles for p in providers),
                "trusted": sum("trusted" in p.roles for p in providers),
                "wrapped": sum(p.kind == "wrapped" for p in providers),
                "independent": sum(p.kind == "independent" for p in providers),
            },
            "selection": {
                "pairing": "agreement",
                "cross_family": relayer.market.cross_family,
                "ladder": relayer.market.ladder,
            },
            "benchmark": benchmark_info() if benchmark_info else None,
            "chat": chat_info() if chat_info else None,
            "mpp": mpp_info(),
            "public_pricing": public_pricing(settings),
            "paths": {
                "mpp": gateway is not None and runtime.custodial is not None,
                "custodial": runtime.custodial is not None,
                "sending": runtime.sender.status() if runtime.sender is not None else {"sending": False},
                "custodial_caller": to_hex(runtime.custodial.address) if runtime.custodial else None,
                "non_custodial": True,
            },
            "charging": {
                "no_answer": "nothing is charged when a job ends with no answer",
                "pay_on_agreement": "a provider is paid only when its answer equals the final answer",
            },
            "limits": {
                "max_prompt_chars": settings.max_prompt_chars,
                "trial_runs_per_ip_per_month": settings.trial_runs_per_ip_per_month,
            },
            "stats": stats_body(),
        }

    def mpp_info() -> dict[str, Any] | None:
        if gateway is None:
            return None
        prices: dict[str, str | None] = {}
        for task_class in settings.task_classes:
            try:
                prices[task_class] = str(answer_price(task_class))
            except Exception:  # noqa: BLE001 - a class nobody quotes has no price; the description must still answer
                prices[task_class] = None
        return gateway.describe() | {
            "answer_price": prices,
            "answer_price_rule": "the amount a 402 names is an escrow: the most the job can cost at the providers' "
            "current bids (every rung, the percentage fee, the flat fee, and settlement gas the flat fee does not "
            "cover). The service operates the current providers and may earn a margin on their bids. The payment keeps what the job actually cost; the rest is refunded",
            "pricing": pricing_terms(),
            "custody": "custodial for the duration of one job: the payment goes to the service, and the service's "
            "own caller account signs and funds the job at the settlement contract",
        }

    @app.get("/v1/providers")
    def list_providers(_: IpSubject) -> dict[str, Any]:
        return {
            "providers": [
                {
                    "address": p.address, "task_classes": list(p.task_classes), "roles": list(p.roles),
                    "family": p.family, "kind": p.kind, "name": p.name, "model": p.model,
                    "size": p.size or None, "privacy": p.privacy or None,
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
    def propose(body: ProposalRequest, subject: IpSubject) -> dict[str, Any]:
        """Non-custodial path, step one: the relayer picks the pair and returns the one job
        authorization for the caller to check and sign. Nothing is reserved or charged."""
        if not store.window_hit("jobs_ip", subject, 60, config.jobs_per_ip_per_minute):
            raise ApiError(
                429, "rate_limited", "too many proposal requests from this address",
                retry_after=60 - store.now() % 60,
            )  # fmt: skip
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        nonce = None if body.nonce is None else int(body.nonce)
        caller = from_hex(body.caller, 20)
        only = subset_of(body.providers)
        relayer.check_subset(task_class, only)
        # The pair is asked whether it has an answer before the authorization is written, so that the
        # caller signs once. That is work the providers pay for, so it is done only for a request the
        # caller key signed (anybody can name any address), and then only for a caller with locked credit
        # and not without limit (`may_prepare`). Without the signature the proposal is written unasked.
        proven = False
        if body.request is not None:
            asked = JobRequest.of(caller, body.prompt, task_class, int(body.request.issued_at))
            relayer.prove_request(asked, from_hex(body.request.signature))
            proven = True
        origin = "operator" if caller in relayer.market.operator_callers else "third_party"
        with relayer.traced("non_custodial", origin, task_class):
            proposal = relayer.propose(
                caller, body.prompt, task_class, body.budget, nonce,
                prepare=proven and relayer.may_prepare(caller, task_class, only), only=only,
            )  # fmt: skip
        return proposal.to_json() | {
            "domain": domain.typed_data_domain(),
            "typed_data": authorization_typed_data(domain, proposal.authorization),
            "note": "one job per request: the authorization names the low-cost pair, the mid provider (zero when "
            "there is none) and the trusted provider; the budget covers all of them with the percentage fee and "
            "the contract's flat per-job fee",
            "flat_fee": backend.flat_fee(),
            "prepared": proven,  # False: nobody was asked; send a signed `request` to have the pair asked first
            # What the caller holds at the contract and how much more a voucher may bring in under its caps.
            "credit": relayer.deposit_limits(caller),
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

    pending_doc: dict[int | str, dict[str, Any]] = {202: {"description": "Still running at VW_ANSWER_WAIT_SECONDS: poll `poll_url`"}}

    @app.post("/v1/answers", responses={402: {"description": "Payment required"}, **pending_doc})
    def answers(
        request: Request, body: MarketAnswerRequest, key: MaybeKey,
        idempotency_key: Annotated[str | None, Header(description="keyed requests: send the same key with a retry and it is one job, charged once")] = None,
    ) -> Response:  # fmt: skip
        """A verified answer. Three ways to pay: an `authorization` the caller signed itself (non-custodial:
        the contract charges the caller's own channel credit); an API key (custodial: the service signs the job
        from an account it holds and debits the key's credit); or neither, which gets a 402 with an MPP
        challenge to pay with a stock MPP client (custodial for that one job; see mpp_gateway.py). A job still
        running after `VW_ANSWER_WAIT_SECONDS` is answered 202 with a `poll_url` (GET /v1/answers/{id})."""
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        rid = request_id(request)
        only = subset_of(body.providers)
        if body.authorization is not None:
            if only is not None:
                raise ApiError(400, "limits_after_signing", "the authorization names its providers: send `providers` to POST /v1/jobs")
            try:
                auth = JobAuthorization.from_json(body.authorization.authorization)
                signature = from_hex(body.authorization.signature)
            except (KeyError, TypeError, ValueError):
                raise ApiError(400, "bad_authorization", "the authorization is malformed") from None
            voucher = body.voucher

            def signed_work() -> Outcome:
                channel_id = None
                if voucher is not None:
                    channel_id = relayer.accept_voucher(*_voucher(voucher))["channel_id"]
                result = relayer.answer_signed(body.prompt, task_class, auth, signature, channel_id=channel_id, checks=checks_of(body.checks))
                origin = "operator" if auth.caller in relayer.market.operator_callers else "third_party"
                log_job(rid, result, None, origin)
                if result.settlement_status == "abandoned" and result.attempt.declined:
                    raise ApiError(
                        409, "provider_declined",
                        "a provider named in the authorization has no answer for this prompt, so the job was not run: "
                        "nothing is charged and its nonce is unused. Ask POST /v1/jobs again and sign the new authorization",
                        declined=[to_hex(provider) for provider in result.attempt.declined], receipt_id=result.receipt_id,
                    )  # fmt: skip
                return Outcome(200, answer_body(result, "non_custodial", False))

            return jobs.submit(route="answers", key_id=None, work=signed_work, request_id=rid)
        relayer.check_subset(task_class, only)  # before a payment is asked for
        if key is None:
            return payment_required() if gateway is None else paid_answer(request, body, task_class)
        custodial = runtime.custodial
        if custodial is None:
            raise ApiError(501, "custodial_path_off", "this service holds no caller account; sign the job yourself")
        retry = Retry.of(idempotency_key, key.wallet_id, body)
        return jobs.once(retry, lambda: keyed_answer(rid, body, key, custodial, task_class, only, retry))

    @app.post("/v1/agent-answers", responses=pending_doc)
    def agent_answer(
        request: Request, body: AgentAnswerRequest, key: MaybeKey,
        idempotency_key: Annotated[str, Header()],
    ) -> Response:
        """A serial, prepaid checked step. Both limits use micro-USD. No external actions or transcript storage."""
        if key is None:
            raise ApiError(401, "missing_key", "agent steps require an API key")
        custodial = runtime.custodial
        if not settings.agent_runs_enabled or billed is None or metered is None or custodial is None:
            raise ApiError(501, "agent_runs_off", "agent steps require enabled runs and per-job billing")
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        only = subset_of(body.providers)
        retry = Retry.of(idempotency_key, key.wallet_id, body)
        assert retry is not None
        terms = RunTerms(body.run_id, body.limit_micro, body.max_step_micro)

        def start() -> Response:
            relayer.check_subset(task_class, only)
            return keyed_answer(request_id(request), body, key, custodial, task_class, only, retry, terms)

        return jobs.once(retry, start)

    @app.get("/v1/agent-runs/{run_id}")
    def agent_status(run_id: str, key: MaybeKey) -> dict[str, Status]:
        """The wallet's current limit, charges, pending hold and remaining room, in micro-USD, and the pause if any."""
        if key is None:
            raise ApiError(401, "missing_key", "agent runs require an API key")
        with store.database.begin(False) as con:
            return status_in(con, key.wallet_id, run_id)

    @app.post("/v1/agent-runs/{run_id}/resume")
    def agent_resume(run_id: str, body: AgentResumeRequest, key: MaybeKey) -> dict[str, Status]:
        """Lifts the pause an interrupted step left, named by the `pause_id` of the run's status. The limit and what
        was spent do not change; the interrupted step's own key stays closed, so send that step again with a new one."""
        if key is None:
            raise ApiError(401, "missing_key", "agent runs require an API key")
        outcome = "failed"
        try:
            with store.database.begin(True) as con:
                state, lifted = resume_in(con, key.wallet_id, run_id, body.pause_id)
            outcome = "resumed" if lifted else "not_paused"
        except ApiError as error:
            outcome = error.code
            raise
        finally:
            log(
                logger, "agent_run_resume", key_id=key.id, scope=scope_of(key.wallet_id, run_id), pause_id=body.pause_id,
                at=store.now(), outcome=outcome,
            )  # fmt: skip
        return state

    def keyed_answer(
        rid: str, body: MarketAnswerRequest | AgentAnswerRequest, key: KeyRow, custodial: Signer, task_class: str, only: Subset | None,
        retry: Retry | None, agent: RunTerms | None = None,
    ) -> Response:  # fmt: skip
        if billed is not None and metered is not None:
            hold, run_job, job_id = billed(key, body.prompt, task_class, only=only, checks=checks_of(body.checks), retry=retry, agent=agent)
            shape = metered

            def billed_work() -> Outcome:
                run = run_job()
                log_job(rid, run.raw, key.id, run.origin)
                return Outcome(200, shape(answer_body(run.raw, "custodial", True), run, hold), run=run)

            return jobs.submit(route="answers", key_id=key.id, work=billed_work, hold=hold, request_id=rid, job_id=job_id)
        assert isinstance(body, MarketAnswerRequest)
        origin = "operator" if key.operator or key.id in config.operator_key_ids else "third_party"

        def work() -> Outcome:
            budget = body.max_price or relayer.worst_case(task_class, only)
            result = relayer.answer_custodial(
                custodial, body.prompt, task_class, budget, key_id=key.id, origin=origin, train=True, only=only,
                checks=checks_of(body.checks),
            )
            log_job(rid, result, key.id, origin)
            return Outcome(200, answer_body(result, "custodial", True))

        return jobs.submit(route="answers", key_id=key.id, work=work, request_id=rid, retry=retry)

    @app.post("/v1/try", responses=pending_doc)
    def try_it(request: Request, body: MarketAnswerRequest, subject: IpSubject) -> Response:
        """A free trial run, paid for by the operator and counted as `trial`, never as customer traffic."""
        check_prompt(body.prompt)
        task_class = task_class_of(body.task_class)
        custodial = runtime.custodial
        if custodial is None:
            raise ApiError(501, "custodial_path_off", "trial runs need the service-held caller account")
        if subset_of(body.providers) is not None:
            raise ApiError(400, "limits_need_payment", "a free trial cannot choose its providers; use an API key or pay per request")
        rid = request_id(request)

        def work() -> Outcome:
            budget = relayer.worst_case(task_class)
            # Trials that are running count against today's budget with their whole budget, in the same
            # locked step that checks it: requests arriving together cannot all pass under the cap.
            with trial_lock:
                if store.spend_today(TRIAL_BUCKET) + trials_running[0] >= settings.trial_daily_spend_cap_nano:
                    raise ApiError(429, "trial_budget_exhausted", "the shared trial budget for today is used up")
                trials_running[0] += budget * 1_000
            try:
                runs_left = take_trial_runs(subject)
                result = relayer.answer_custodial(custodial, body.prompt, task_class, budget, key_id=None, origin="trial", checks=checks_of(body.checks))
                # A trial asks more providers than it uses, and the operator pays for all of them.
                store.spend_add(TRIAL_BUCKET, max(result.charged, result.asked_cost) * 1_000)
            except ApiError as error:
                if error.code == "trial_too_slow":  # the providers were asked all the same
                    store.spend_add(TRIAL_BUCKET, budget * 1_000)
                raise
            finally:
                with trial_lock:
                    trials_running[0] -= budget * 1_000
            log_job(rid, result, None, "trial")
            return Outcome(200, answer_body(result, "custodial", False) | {"trial": trial_left(runs_left)})

        return jobs.submit(route="try", key_id=None, work=work, request_id=rid)

    @app.post("/v1/evaluations", status_code=501)
    def evaluations_off(_: IpSubject) -> JSONResponse:
        body = {"error": {"code": "not_in_market_mode", "message": "evaluations run in recorded or live mode"}}
        return JSONResponse(body, status_code=501)

    # ---- discovery ---------------------------------------------------------------------------

    def answer_payment_info() -> dict[str, Any]:
        """`x-payment-info` of `POST /v1/answers` for `/openapi.json` (see discovery.py)."""
        if gateway is None:
            # Not payable by a stock client: the caller signs a job authorization against channel credit.
            return {
                "offers": [
                    {
                        "method": "tempo", "intent": "session", "currency": to_hex(relayer.market.token), "amount": None,
                        "description": "Channel whose payee is the WorkSettlement contract; charged per job by the "
                        "contract, only for answers that match the final answer. Nothing is charged for no answer.",
                    }
                ],
                "network": f"eip155:{domain.chain_id}", "recipient": to_hex(domain.verifying_contract), "unitType": "request",
            }  # fmt: skip
        default = settings.task_classes[0]
        try:
            prices = [answer_price(task_class) for task_class in settings.task_classes]
            amount: int | None = prices[0]
            # From what an agreed answer is charged to the escrow, which is what the 402 asks for up front.
            least = min(relayer.best_case(task_class) for task_class in settings.task_classes)
            listing = gateway.listing(least, max(prices))
        except Exception:  # noqa: BLE001 - the description of the offer must not fail with the providers or the chain
            amount, listing = None, {}
        return {
            "offers": [
                gateway.offer(
                    amount,
                    f"One verified answer, at the winning provider bids plus the protocol fees. The amount is the escrow for task class "
                    f"'{default}' when this document was written: the most a job can cost at the providers' current "
                    "bids (every rung, the contract's fees). The payment keeps what the job actually cost, which for "
                    "an agreed job is the two low-cost bids plus fees, and the rest is refunded to the payer. The "
                    "escrow follows the bids and the task class; the 402 challenge of a request states it.",
                )
            ],
            "network": f"eip155:{gateway.settings.chain_id}", "recipient": gateway.settings.recipient,
            "unitType": "request", "dynamic": True, **listing,
        }  # fmt: skip

    def empty_answer_request(request: Request) -> Response:
        """The 402 of `POST /v1/answers` for a request with no body: a directory probes a paid endpoint that way
        and lists it only if the challenge comes before validation. A payment client pays any 402 by itself, so
        a payment for an empty request can arrive: nothing is run and all of it is owed back."""
        assert gateway is not None
        default = settings.task_classes[0]
        outcome = gateway.charge(
            request, product="answer", price=lambda: answer_price(default),
            description="Send a prompt to buy an answer. A payment for this empty request is refunded", terms=pricing_terms(),
        )  # fmt: skip
        if not isinstance(outcome, Paid):
            return outcome
        row = gateway.owe_refund(outcome, EMPTY_REQUEST)
        return failed_after_payment(outcome, row, "empty_request", "The request had no prompt, so nothing was run.", 422)

    if paid_operations is not None:
        paid_operations["/v1/answers"] = answer_payment_info
    if paid_probes is not None and gateway is not None and runtime.custodial is not None:
        paid_probes["/v1/answers"] = empty_answer_request
    app.state.market = runtime


PULLED_TOPIC = keccak256(b"Pulled(address,address,uint256,uint256)")


def voucher_pulled(rpc: Any, contract: bytes, tx_hash: str, voucher: Mapping[str, Any]) -> bool:
    """Whether the transaction succeeded and the settlement contract logged, in it, a `Pulled` for the
    voucher's payer and token up to at least the voucher's cumulative amount. One read, nothing sent."""
    try:
        receipt = rpc("eth_getTransactionReceipt", [tx_hash])
        if not isinstance(receipt, dict) or int(str(receipt.get("status", "0x0")), 16) != 1:
            return False
        payer, token = (from_hex(voucher["descriptor"][i], 20) for i in (0, 3))
        wanted = int(voucher["cumulative_amount"])
        for entry in receipt.get("logs", []):
            topics = [from_hex(topic, 32) for topic in entry["topics"]]
            if from_hex(entry["address"], 20) != contract or len(topics) != 3 or topics[0] != PULLED_TOPIC:
                continue
            if topics[1][12:] == payer and topics[2][12:] == token and int(entry["data"][2:66], 16) >= wanted:
                return True
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return False


def confirm_batch(runtime: MarketRuntime, batch_id: int, tx_hash: str, requeue: bool = False) -> dict[str, Any]:
    """After an operator sent a batch: read back from the chain what the batch was for (each job's
    `JobSettled` event, a voucher's `Pulled`, a posted trusted answer). A batch the chain does not
    show stays unsent."""
    if runtime.rpc is None:
        raise ValueError("confirming a batch needs the chain backend")
    rpc = runtime.rpc
    contract = runtime.relayer.domain.verifying_contract
    # Search a bounded window ending at the block that mined this transaction: a node refuses a range from
    # genesis, and a job settled by an earlier send of the same batch is still inside the window.
    receipt = rpc("eth_getTransactionReceipt", [tx_hash])
    end = receipt.get("blockNumber") if isinstance(receipt, dict) else None
    # Jobs it did not settle are requeued only on the sender's word (`requeue`: the hash is one it recorded for
    # this batch), never on an operator-supplied hash, and only when the transaction was included, did not
    # revert, and went to this settlement contract.
    succeeded = (
        requeue and isinstance(receipt, dict) and receipt.get("blockNumber") is not None and str(receipt.get("status")) == "0x1"
        and str(receipt.get("to", "")).lower() == to_hex(contract).lower()
    )  # fmt: skip

    def find(auth: JobAuthorization) -> JobSettled | None:
        top = end if isinstance(end, str) else rpc("eth_blockNumber", [])
        if not isinstance(top, str):
            raise RpcError("the node reported no block number; the read is not attempted over an unbounded range")
        last = int(top, 16)
        return find_settlement(rpc, contract, auth, max(0, last - SETTLEMENT_LOOKBACK_BLOCKS), last)

    return runtime.relayer.confirm(
        batch_id, tx_hash, find,
        pulled=lambda tx, voucher: voucher_pulled(rpc, contract, tx, voucher), succeeded=succeeded,
    )  # fmt: skip


__all__ = ["ASSUMPTIONS", "MarketRuntime", "add_market_routes", "build_market", "confirm_batch", "market_settings"]
