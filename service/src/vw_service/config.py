"""All configuration in one place, including the placeholder pricing.

Settings are built from the environment the process was started with (`Settings.from_env`). This
module never reads a file and never writes to the environment. Tests build `Settings` directly.

Units: prices, charges and credit are integer micro-dollars (1 USD = 1_000_000), the same 6-decimal
unit the client backend uses. Real model cost is far below one micro-dollar per call, so it is
tracked in integer nano-dollars (1 USD = 1_000_000_000).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

from vw_client.model import MAX_FEE_BPS, all_in

from .db import POSTGRES_SCHEMES, SQLITE_SCHEME
from .safe_http import LocalEndpoints

MICRO = 1_000_000
NANO = 1_000_000_000
MODES = ("recorded", "live", "market")
MARKET_BACKENDS = ("chain", "memory")
OUSD = "0x20c0000000000000000000006a37da5c996874be"  # Tempo mainnet and testnet, 6 decimals
PAIRINGS = ("agreement", "spec")
EDGE_KEY_ENV = "VW_EDGE_SECRET"  # shared with the CDN, see Settings.edge_required
TASK_CLASS_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,31}$"


class ConfigError(Exception):
    """The service was configured in a way it refuses to start with."""


def usd_to_micro(text: str) -> int:
    """Exact decimal USD to integer micro-dollars. Rejects more than 6 decimals; no floats involved."""
    scaled = _decimal(text) * MICRO
    if scaled != scaled.to_integral_value():
        raise ConfigError(f"{text!r} has more than 6 decimal places")
    return int(scaled)


def usd_to_nano(text: str) -> int:
    """Decimal USD to integer nano-dollars, rounded up."""
    return int((_decimal(text) * NANO).to_integral_value(rounding=ROUND_CEILING))


def float_usd_to_nano(usd: float) -> int:
    """A recorded or computed cost as integer nano-dollars."""
    return round(usd * NANO)


def nano_to_usd(nano: int) -> float:
    """For JSON output of model cost only. Credit and charges are never converted to floats."""
    return nano / NANO


def micro_to_usd_str(micro: int) -> str:
    sign = "-" if micro < 0 else ""
    whole, frac = divmod(abs(micro), MICRO)
    return f"{sign}{whole}.{frac:06d}"


def public_pricing(settings: Settings) -> dict[str, Any] | None:
    """What a visitor who is not signed in may see: the per-job prices and the trial credit. None unless
    billing is per job, the only mode with a posted price per job."""
    billing = settings.billing
    if billing.mode != "per_job":
        return None
    shadow = billing.shadow_price_micro if billing.shadow_price_micro is not None else billing.job_price_micro
    return {
        "job_price_usd": micro_to_usd_str(billing.job_price_micro),
        "class_prices_usd": {name: micro_to_usd_str(price) for name, price in billing.class_prices},
        "shadow_price_usd": micro_to_usd_str(shadow),
        "trial_credit_usd": micro_to_usd_str(settings.signup.trial_credit_micro) if settings.signup.enabled else None,
    }


def _decimal(text: str) -> Decimal:
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        raise ConfigError(f"{text!r} is not a decimal number") from None
    if not value.is_finite() or value < 0:
        raise ConfigError(f"{text!r} must be a finite non-negative number")
    return value


@dataclass(frozen=True)
class Pricing:
    """PLACEHOLDER prices. Nothing here was derived from real costs or tested on customers."""

    low_cost_price: int = 10_000  # micro-dollars a low-cost provider is paid per accepted answer
    trusted_price: int = 100_000  # micro-dollars the trusted provider is paid when it settles a job
    fee_bps: int = 200  # total fee; half is added to the caller's charge, half taken from the provider

    def __post_init__(self) -> None:
        if self.low_cost_price <= 0 or self.trusted_price <= 0:
            raise ConfigError("prices must be positive micro-dollar integers")
        if not 0 <= self.fee_bps <= MAX_FEE_BPS:
            raise ConfigError(f"fee_bps must be within 0..{MAX_FEE_BPS}")

    @property
    def required_budget(self) -> int:
        """SPEC section 2: the escrow must cover both low-cost providers and the trusted one, fees included."""
        return 2 * all_in(self.low_cost_price, self.fee_bps) + all_in(self.trusted_price, self.fee_bps)


@dataclass(frozen=True)
class LiveSettings:
    """Only used in live mode. Every field comes from the process environment."""

    base_url: str
    api_key: str = field(repr=False)
    low_cost_models: tuple[str, ...]
    trusted_model: str
    daily_spend_cap_nano: int  # all callers together, per UTC day
    key_daily_spend_cap_nano: int  # one API key, per UTC day
    request_spend_cap_nano: int
    low_cost_in_nano_per_mtok: int  # nano-dollars per million prompt tokens
    low_cost_out_nano_per_mtok: int
    trusted_in_nano_per_mtok: int
    trusted_out_nano_per_mtok: int
    max_tokens: int = 1024
    timeout_seconds: float = 60.0


DEFAULT_CHAINS = (31337, 42431)  # a local node, Tempo testnet
TEMPO_MAINNET = 4217
MAX_GAS_PER_TRANSACTION = 30_000_000  # Tempo's cap on one transaction
KMS_KEY = re.compile(
    r"arn:aws[a-z-]*:kms:[a-z0-9-]+:\d{12}:(key|alias)/[A-Za-z0-9/_+=,.@:-]+"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|mrk-[0-9a-f]{32}|alias/[A-Za-z0-9/_-]+"
)


@dataclass(frozen=True)
class MarketConfig:
    """The provider market (`VW_MODE=market`). Holds no secret: the custodial caller key is named by
    an environment variable and read once, when the app is built."""

    settlement_address: str  # the WorkSettlement proxy, 0x + 40 hex
    backend: str = "chain"  # "chain": simulate against an RPC node and hand unsigned batches to the operator
    rpc_url: str = field(default="", repr=False)  # may carry an API key in its path
    token: str = OUSD
    custodial_key_env: str = "VW_MARKET_CUSTODIAL_KEY"  # the NAME of the variable; empty: no custodial path
    token_key_env: str = "VW_MARKET_TOKEN_KEY"  # the NAME of the variable holding the key that encrypts provider tokens
    watch_seconds: int = 30  # how often the service flushes and watches deadlines on its own; 0: never
    post_margin: int = 300  # seconds before the end of a trusted window at which an unsettled answer is posted
    release: str = ""  # VW_RELEASE: the deployed release, written on each job for routing studies
    auto_approve: bool = False
    cross_family: bool = True
    ladder: bool = True
    allow_loopback_http: bool = False
    # Exact http://127.0.0.1:PORT[/path] URLs of the operator's own providers in the same task (a sidecar).
    local_provider_endpoints: tuple[str, ...] = ()
    flush_inline: bool = True
    reveal_window: int = 120
    trial_fanout: int = 5  # the most low-cost providers a free trial asks; each buys its answer
    max_fee_bps: int = 200
    memory_fee_bps: int = 200  # backend "memory" only
    jobs_per_ip_per_minute: int = 20  # POST /v1/jobs, per requester address, on top of the general per-address limit
    operator_key_ids: tuple[int, ...] = ()  # API keys that are the operator's own (demo, measurement)
    operator_callers: tuple[str, ...] = ()  # caller addresses that are the operator's own
    stats_cache_seconds: int = 60
    # Keys by role. A role's key is a local key in the variable its `*_key_env` names, or a key in AWS KMS named
    # by id, alias or ARN: one or the other, and never the same key for two roles. The contract OWNER key has no
    # setting here on purpose: upgrades, fees, caps and allowlists are never done by the service.
    custodial_kms_key: str = ""
    relayer_key_env: str = "VW_MARKET_RELAYER_KEY"  # the NAME of the variable holding the relayer's local key
    relayer_kms_key: str = ""
    # Chains. `chain_id` is the chain the node must be on (0: any allowed chain, only while sending is off).
    chain_id: int = 0
    allowed_chains: tuple[int, ...] = DEFAULT_CHAINS
    allow_mainnet: bool = False
    # Sending (off by default): the service signs with the relayer key and submits its own transactions.
    send: bool = False
    # The custodial caller's credit lock is renewed before it runs out (credit_lock.py). Needs VW_MPP_AUTO_REFUND.
    renew_lock: bool = False
    send_seconds: int = 10  # how often unsent batches are looked at
    fee_token: str = ""  # the stablecoin gas is paid in (a Tempo transaction); empty: a plain EIP-1559 transaction
    max_fee_per_gas: int = 0  # refuse to send above this
    max_priority_fee_per_gas: int = 0  # 0: no separate cap below max_fee_per_gas
    max_gas: int = MAX_GAS_PER_TRANSACTION  # refuse a transaction that needs more
    daily_gas_usd_micro: int = 0  # stop sending for the day once this much was spent on gas
    stuck_seconds: int = 60  # a transaction with no receipt after this long is replaced
    send_attempts: int = 3  # failed dry runs or reverts after which a batch is left for the operator

    def __post_init__(self) -> None:
        if self.custodial_kms_key and not KMS_KEY.fullmatch(self.custodial_kms_key):
            raise ConfigError("VW_MARKET_CUSTODIAL_KMS_KEY must be a KMS key id, alias or ARN")
        if self.relayer_kms_key and not KMS_KEY.fullmatch(self.relayer_kms_key):
            raise ConfigError("VW_MARKET_RELAYER_KMS_KEY must be a KMS key id, alias or ARN")
        if self.custodial_kms_key and self.custodial_kms_key == self.relayer_kms_key:
            raise ConfigError("the custodial caller and the relayer must use different KMS keys")
        if not self.allowed_chains or any(chain <= 0 for chain in self.allowed_chains):
            raise ConfigError("VW_MARKET_ALLOWED_CHAINS must be a comma-separated list of chain ids")
        if TEMPO_MAINNET in self.allowed_chains and not self.allow_mainnet:
            raise ConfigError("mainnet (4217) among VW_MARKET_ALLOWED_CHAINS additionally needs VW_MARKET_ALLOW_MAINNET=1")
        if self.chain_id and self.chain_id not in self.allowed_chains:
            raise ConfigError("VW_MARKET_CHAIN_ID is not among VW_MARKET_ALLOWED_CHAINS")
        if self.fee_token and not re.fullmatch(r"0x[0-9a-fA-F]{40}", self.fee_token):
            raise ConfigError("VW_MARKET_FEE_TOKEN must be an address, or 'none'")
        if not 0 < self.max_gas <= MAX_GAS_PER_TRANSACTION:
            raise ConfigError(f"VW_MARKET_MAX_GAS must be at most {MAX_GAS_PER_TRANSACTION}")
        if self.send:
            if self.backend != "chain":
                raise ConfigError("VW_MARKET_SEND needs the chain backend")
            if not self.chain_id:
                raise ConfigError("VW_MARKET_SEND needs VW_MARKET_CHAIN_ID: the one chain transactions may go to")
            if self.max_fee_per_gas <= 0 or self.daily_gas_usd_micro <= 0:
                raise ConfigError("VW_MARKET_SEND needs VW_MARKET_MAX_FEE_PER_GAS and VW_MARKET_DAILY_GAS_USD, both above zero")
            if self.max_priority_fee_per_gas < 0 or self.max_priority_fee_per_gas > self.max_fee_per_gas:
                raise ConfigError("VW_MARKET_MAX_PRIORITY_FEE_PER_GAS must be between 0 and VW_MARKET_MAX_FEE_PER_GAS")
            if self.stuck_seconds < 5 or self.send_seconds < 1 or self.send_attempts < 1:
                raise ConfigError("VW_MARKET_STUCK_SECONDS, VW_MARKET_SEND_SECONDS or VW_MARKET_SEND_ATTEMPTS out of range")
            if not (self.relayer_kms_key or self.relayer_key_env):
                raise ConfigError("VW_MARKET_SEND needs a relayer key: VW_MARKET_RELAYER_KMS_KEY or VW_MARKET_RELAYER_KEY")
        try:
            LocalEndpoints(self.local_provider_endpoints)
        except ValueError as error:
            raise ConfigError(f"VW_MARKET_LOCAL_PROVIDER_ENDPOINTS: {error}") from None
        if self.backend not in MARKET_BACKENDS:
            raise ConfigError(f"VW_MARKET_BACKEND must be one of {MARKET_BACKENDS}")
        for name, value in (("VW_MARKET_SETTLEMENT_ADDRESS", self.settlement_address), ("VW_MARKET_TOKEN", self.token)):
            if not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
                raise ConfigError(f"{name} must be an address: 0x and 40 hex digits")
        for caller in self.operator_callers:
            if not re.fullmatch(r"0x[0-9a-fA-F]{40}", caller):
                raise ConfigError("VW_MARKET_OPERATOR_CALLERS must be addresses")
        if self.backend == "chain" and not self.rpc_url:
            raise ConfigError("market mode with the chain backend needs VW_MARKET_RPC_URL")
        if not 0 <= self.max_fee_bps <= MAX_FEE_BPS or self.reveal_window < 10 or self.stats_cache_seconds < 0:
            raise ConfigError("market fee, reveal window or stats cache setting out of range")


@dataclass(frozen=True)
class BenchmarkSettings:
    """The benchmark (`POST /v1/benchmarks`). Free by default; a nonzero price turns on the paid flow (MPP
    credential, or an API key and the operator's paid flag). Holds no secret: keys are named, not stored."""

    config_path: str = ""  # a vw_client.benchmark configuration (models, arms, prices); empty: benchmarks are off
    price_micro: int = 0  # the price of one benchmark, micro-dollars; 0: free runs (see free_runs_per_account)
    max_examples: int = 100
    max_budget_nano: int = 5 * NANO  # the most inference one run may be allowed, nano-dollars
    retention_days: int = 30  # a stored report is removed this long after the benchmark was created
    unpaid_per_key: int = 1  # with a nonzero price: unpaid benchmarks one key may have within the retention period
    free_runs_per_account: int = 3  # with price 0: benchmarks one account (or operator-made key) may run, ever
    free_daily_spend_nano: int = 25 * NANO  # with price 0: inference all free benchmarks together may use per UTC day
    data_key_env: str = "VW_BENCHMARK_DATA_KEY"  # the NAME of the variable holding the key that seals reports
    purge_seconds: int = 3600  # how often expired reports are removed on a timer; 0: no timer

    def __post_init__(self) -> None:
        if not 1 <= self.max_examples <= 100:
            raise ConfigError("the benchmark's example limit must be within 1..100")
        if self.price_micro < 0 or self.max_budget_nano <= 0 or self.retention_days < 1 or self.unpaid_per_key < 1 or self.purge_seconds < 0:
            raise ConfigError("benchmark price, budget, retention or unpaid limit out of range")
        if self.free_runs_per_account < 0 or self.free_daily_spend_nano < 0:
            raise ConfigError("VW_BENCHMARK_FREE_RUNS_PER_ACCOUNT and VW_BENCHMARK_FREE_DAILY_USD must not be negative")

    @property
    def free(self) -> bool:
        return self.price_micro == 0


BILLING_MODES = ("contract", "per_job")
MAX_ANSWER_WAIT_SECONDS = 29
MAILERS = ("none", "log", "http", "ses")


@dataclass(frozen=True)
class BillingSettings:
    """How a keyed job is billed.

    `per_job`: every completed job (an answer was returned) debits the price of its task class, whatever it
    cost to run; a job with no answer is free. The execution cost is recorded beside the price. `contract`:
    the key is debited what the job's settlement charges (the earlier behaviour). `Settings()` built in code
    keeps `contract`; `Settings.from_env` defaults to `per_job`."""

    mode: str = "contract"
    job_price_micro: int = 20_000  # the price of a completed job in a class without its own price
    class_prices: tuple[tuple[str, int], ...] = ()  # (task class, price in micro-dollars)
    shadow_price_micro: int | None = None  # the price of a completed shadow job; None: the same as a job
    gas_nano_per_job: int = 0  # estimated gas of settling one job, nano-dollars, counted in its execution cost
    low_balance_bps: int = 2000  # notify once when the balance falls below this share of the last grant
    topup_instructions: str = "ask the operator to add paid credit to your account"

    def __post_init__(self) -> None:
        if self.mode not in BILLING_MODES:
            raise ConfigError(f"VW_BILLING must be one of {BILLING_MODES}")
        prices = [self.job_price_micro, *(price for _, price in self.class_prices)]
        if self.shadow_price_micro is not None:
            prices.append(self.shadow_price_micro)
        if any(price <= 0 for price in prices):
            raise ConfigError("job prices must be above zero")
        if self.gas_nano_per_job < 0 or not 0 <= self.low_balance_bps <= 10_000:
            raise ConfigError("VW_GAS_ESTIMATE_USD_PER_JOB or VW_LOW_BALANCE_BPS out of range")

    @property
    def per_job(self) -> bool:
        return self.mode == "per_job"

    def price(self, task_class: str, kind: str = "answer") -> int:
        """The customer price of one completed job of `kind` ("answer" or "shadow") in `task_class`."""
        if kind == "shadow" and self.shadow_price_micro is not None:
            return self.shadow_price_micro
        return dict(self.class_prices).get(task_class, self.job_price_micro)

    @property
    def lowest_price(self) -> int:
        candidates = [self.job_price_micro, *(price for _, price in self.class_prices)]
        if self.shadow_price_micro is not None:
            candidates.append(self.shadow_price_micro)
        return min(candidates)


@dataclass(frozen=True)
class ChatSettings:
    """Chat turns (`chat.py`): `POST /v1/chat/completions`, paid from account credit. Market mode only."""

    enabled: bool = False  # VW_CHAT=1
    fee_bps: int = 200  # what the service adds to the provider's price of a turn
    max_turn_micro: int = 50_000  # the most a provider may be paid for one turn; the hold is this and the fee
    max_body_bytes: int = 2 * 1024 * 1024  # a conversation is longer than any other request
    per_key_per_minute: int = 60  # turns per account
    concurrent_per_key: int = 4  # turns one account may have running at once, in one process
    # Turns per account and hour that may end with a provider paid and nothing to charge for (the model was
    # paid and gave nothing, or the turn timed out). Past that the account waits: such turns cost the
    # provider money and the account none, so they must not be free without end.
    failed_per_key_per_hour: int = 10
    # How long a turn may take before the caller is told it timed out. A gateway in front of the service cuts
    # requests off (AWS API Gateway at 30 seconds), so this stays below.
    turn_seconds: float = 27.0
    attempts: int = 3  # providers asked for one turn, cheapest first, before giving up
    info_seconds: float = 3.0  # how long a provider has to say whether it serves chat
    terms_cache_seconds: float = 60.0  # how long that answer is used
    keepalive_seconds: float = 10.0  # a streamed turn sends a comment this often while the model works

    def __post_init__(self) -> None:
        if not 0 <= self.fee_bps <= 10_000 or self.max_turn_micro <= 0 or self.max_body_bytes <= 0:
            raise ConfigError("VW_CHAT_FEE_BPS must be within 0..10000; VW_CHAT_MAX_TURN_USD and VW_CHAT_MAX_BODY_BYTES above zero")
        if min(self.per_key_per_minute, self.attempts, self.concurrent_per_key, self.failed_per_key_per_hour) <= 0:
            raise ConfigError("the chat limits per account and VW_CHAT_ATTEMPTS must be positive")
        if min(self.turn_seconds, self.info_seconds, self.keepalive_seconds) <= 0 or self.terms_cache_seconds < 0:
            raise ConfigError("the chat time settings must be above zero")


@dataclass(frozen=True)
class SignupSettings:
    """Self-service signup (`POST /v1/signup`) and the trial credit a verified address gets."""

    switched_on: bool = True  # VW_SIGNUP=0 turns signup and sign-in off even with a mailer
    public_url: str = "http://127.0.0.1:8000"  # the base of the verification link in the email
    frontend_url: str = ""  # when set, links in emails open the web frontend (/verify, /signin) instead of the API's pages
    trial_credit_micro: int = 10_000_000  # granted once per verified address
    link_seconds: int = 3600  # how long a verification link works
    per_ip_per_day: int = 5  # signup requests per address per UTC day
    daily_trial_grant_micro: int = 500_000_000  # trial credit all new accounts together may get per UTC day
    daily_trial_spend_micro: int = 100_000_000  # trial credit all accounts together may spend per UTC day
    # Trial credit all accounts together may spend over the deployment's whole life, holds included; None: no cap.
    total_trial_spend_micro: int | None = None
    keys_per_account: int = 20  # active keys one account may hold
    session_seconds: int = 7 * 86_400  # how long a browser session lasts
    denylist_path: str = ""  # one blocked domain per line; empty: the list shipped with the package
    # "none": no email, so no signup and no sign-in; "http": a transactional email API; "ses": Amazon SES,
    # with AWS credentials from boto3's default chain (the task role); "log": the link is written to the
    # log, accepted only with dev_mode (VW_DEV_MODE=1), because a link is a bearer token.
    mailer: str = "none"
    dev_mode: bool = False
    mail_api_url: str = field(default="", repr=False)
    mail_api_key_env: str = "VW_MAIL_API_KEY"  # the NAME of the variable holding the email API key
    mail_from: str = ""
    mail_reply_to: str = ""  # optional Reply-To, e.g. a support inbox on another domain
    # Sign-in with Google or GitHub (oauth.py): the public client id of each; empty turns it off. The secrets are
    # read from VW_GOOGLE_CLIENT_SECRET and VW_GITHUB_CLIENT_SECRET.
    google_client_id: str = ""
    github_client_id: str = ""
    ses_region: str = ""  # the SES region; empty: boto3's default region

    @property
    def enabled(self) -> bool:
        """Signup and magic-link sign-in are offered only when there is a mailer to send the links."""
        return self.switched_on and self.mailer != "none"

    def __post_init__(self) -> None:
        if self.mailer not in MAILERS:
            raise ConfigError(f"VW_MAILER must be one of {MAILERS}")
        if self.mailer == "log" and not self.dev_mode:
            raise ConfigError("VW_MAILER=log writes sign-in links to the log and is refused outside development (VW_DEV_MODE=1)")
        if self.mailer == "http" and (not self.mail_api_url or not self.mail_from):
            raise ConfigError("VW_MAILER=http needs VW_MAIL_API_URL and VW_MAIL_FROM")
        if self.mailer == "ses" and not self.mail_from:
            raise ConfigError("VW_MAILER=ses needs VW_MAIL_FROM, an address on a domain verified in SES")
        if self.trial_credit_micro < 0 or self.daily_trial_grant_micro < 0 or self.daily_trial_spend_micro < 0:
            raise ConfigError("trial credit settings must not be negative")
        if self.total_trial_spend_micro is not None and self.total_trial_spend_micro < 0:
            raise ConfigError("VW_TRIAL_CREDIT_TOTAL_SPEND_USD must not be negative (leave it empty for no lifetime cap)")
        if self.link_seconds < 60 or self.per_ip_per_day < 1 or self.keys_per_account < 1 or self.session_seconds < 60:
            raise ConfigError("VW_SIGNUP_LINK_SECONDS (at least 60), VW_SIGNUPS_PER_IP_PER_DAY or VW_KEYS_PER_ACCOUNT out of range")
        if not self.public_url.startswith(("https://", "http://")):
            raise ConfigError("VW_PUBLIC_URL must be an http(s) URL")


@dataclass(frozen=True)
class ShadowSettings:
    """Shadow jobs (`POST /v1/shadow`): run beside the customer's own system, off its critical path."""

    workers: int = 2  # shadow jobs run at the same time
    queue_max: int = 1000  # accepted and not yet finished; more is 429 shadow_queue_full
    retention_days: int = 30  # a shadow job's sealed content is removed this long after it was accepted
    recent_changed: int = 10  # changed answers listed on the dashboard

    def __post_init__(self) -> None:
        if self.workers < 1 or self.queue_max < 1 or self.retention_days < 1 or self.recent_changed < 0:
            raise ConfigError("VW_SHADOW_WORKERS, VW_SHADOW_QUEUE_MAX or VW_SHADOW_RETENTION_DAYS out of range")


@dataclass(frozen=True)
class MppSettings:
    """Payment by a stock MPP client (`Authorization: Payment`, Tempo `charge`). Off while `recipient` is
    empty. Holds no secret: the key that signs challenges is named by an environment variable."""

    recipient: str = ""  # the account that receives payments, 0x + 40 hex; empty: MPP payment is off
    currency: str = OUSD  # the TIP-20 token charged
    chain_id: int = 4217  # Tempo mainnet; 42431 is the Moderato testnet
    rpc_url: str = field(default="", repr=False)  # read-only use: a payment is looked up, nothing is sent
    realm: str = "verified-work"  # set it to the public host name of the service
    signing_key_env: str = "MPP_SECRET_KEY"  # the NAME of the variable holding the key that signs challenges
    challenge_seconds: int = 300  # how long a challenge, and with it its escrow, can be paid
    # Refunds of what a purchase did not cost (mpp_refunds.py). Off: they are recorded as owed and sent by hand.
    auto_refund: bool = False  # VW_MPP_AUTO_REFUND=1: the custodial caller key sends them; it must own `recipient`
    min_refund: int = 100  # base units; a smaller refund, after its own gas, is kept and reported (dust)
    refund_daily_cap: int = 50_000_000  # base units refunded per UTC day at most; beyond it refunds wait
    decimals: int = 6

    def __post_init__(self) -> None:
        if not self.recipient:
            return
        for name, value in (("VW_MPP_RECIPIENT", self.recipient), ("VW_MPP_CURRENCY", self.currency)):
            if not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
                raise ConfigError(f"{name} must be an address: 0x and 40 hex digits")
        if int(self.recipient, 16) == 0:
            raise ConfigError("VW_MPP_RECIPIENT must not be the zero address")
        if not self.rpc_url:
            raise ConfigError("MPP payment needs VW_MPP_RPC_URL (in market mode VW_MARKET_RPC_URL is used when it is unset)")
        if self.chain_id < 1 or not 30 <= self.challenge_seconds <= 3600:
            raise ConfigError("VW_MPP_CHAIN_ID or VW_MPP_CHALLENGE_SECONDS (30..3600) out of range")
        if self.min_refund < 0 or self.refund_daily_cap <= 0:
            raise ConfigError("VW_MPP_MIN_REFUND must not be negative and VW_MPP_REFUND_DAILY_USD must be above zero")
        if not self.realm or not self.signing_key_env or self.decimals != 6:
            raise ConfigError("VW_MPP_REALM and VW_MPP_SECRET_KEY_ENV must not be empty")

    @property
    def enabled(self) -> bool:
        return bool(self.recipient)


@dataclass(frozen=True)
class Settings:
    mode: str = "recorded"
    db_path: str = "vw_service.sqlite3"
    # postgres://..., postgresql://... or sqlite:///PATH. Empty: SQLite at db_path. May hold a password.
    database_url: str = field(default="", repr=False)
    pricing: Pricing = field(default_factory=Pricing)
    # Trial (no key) limits.
    trial_runs_per_ip_per_month: int = 5  # no-key demo runs per address per UTC calendar month
    trial_daily_spend_cap_nano: int = NANO  # 1.00 USD of real model cost per UTC day
    # Request limits.
    max_prompt_chars: int = 4000
    max_expected_chars: int = 500
    max_body_bytes: int = 512 * 1024
    # How long POST /v1/answers and /v1/try wait for their job before answering 202 with a URL to poll. A
    # proxy in front of the service cuts requests off (AWS API Gateway at 30 seconds), so this stays below.
    answer_wait_seconds: float = 25.0
    agent_runs_enabled: bool = False
    eval_max_items: int = 50
    trial_eval_max_items: int = 5  # an unkeyed upload uses one trial run per item
    # The task classes callers may name. The operator sets them; the first is the default.
    task_classes: tuple[str, ...] = ("default", "arith", "string", "trace")
    # Pairing rule: "agreement" (vw_client.selection) or "spec" (SPEC v0.1 section 5).
    pairing: str = "agreement"
    pair_explore_bps: int = 500
    pair_min_jobs: int = 3
    pair_prior_weight: int = 8
    # Limits on how far one API key can move the shared selection statistics (see selection_state.py).
    train_jobs_per_key_per_class_per_day: int = 200
    train_key_share_bps: int = 2500
    train_share_min_keys: int = 4
    train_window_days: int = 30  # evidence older than this no longer counts
    train_jobs_per_key_per_class_per_window: int = 1000
    train_few_keys_jobs_per_key: int = 50  # per pair or provider, while fewer than train_share_min_keys keys count
    # Keyed evaluations on metered (live) providers pay for the two single-model baseline calls at
    # model cost plus this margin.
    baseline_margin_bps: int = 2000
    # Fixed one-minute windows.
    rate_per_key_per_minute: int = 120
    rate_per_ip_per_minute: int = 60
    # Network placement.
    cors_origins: tuple[str, ...] = ()
    behind_proxy: bool = False
    trusted_proxy_hops: int = 1
    # Header in which the gateway puts the caller's address, replacing anything the client sent. Empty: not used.
    client_ip_header: str = ""
    # A CDN in front of those proxies adds this secret in X-Impolite-Edge: a request with it came through one more
    # trusted hop (EDGE_KEY_ENV). `edge_required` refuses every other request, once nothing calls the proxy behind the CDN directly.
    edge_required: bool = False
    # Which low-cost model stands for "one low-cost model alone" in evaluations. None: first of the pool.
    baseline_low_cost_model: str | None = None
    # Recorded mode only: which recorded models form the low-cost pool. Empty: the client replay's pool of five.
    recorded_low_cost_models: tuple[str, ...] = ()
    live: LiveSettings | None = None
    market: MarketConfig | None = None
    benchmark: BenchmarkSettings = field(default_factory=BenchmarkSettings)
    mpp: MppSettings = field(default_factory=MppSettings)
    billing: BillingSettings = field(default_factory=BillingSettings)
    signup: SignupSettings = field(default_factory=SignupSettings)
    chat: ChatSettings = field(default_factory=ChatSettings)
    shadow: ShadowSettings = field(default_factory=ShadowSettings)

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ConfigError(f"VW_MODE must be one of {MODES}, got {self.mode!r}")
        if self.mode == "live" and self.live is None:
            raise ConfigError("live mode needs the VW_LIVE_* settings, including both daily spend caps")
        if self.mode == "market" and self.market is None:
            raise ConfigError("market mode needs the VW_MARKET_* settings, at least VW_MARKET_SETTLEMENT_ADDRESS")
        if self.pairing not in PAIRINGS:
            raise ConfigError(f"VW_PAIRING must be one of {PAIRINGS}, got {self.pairing!r}")
        if not self.task_classes or len(set(self.task_classes)) != len(self.task_classes):
            raise ConfigError("VW_TASK_CLASSES must name at least one task class, each once")
        for name in self.task_classes:
            if not re.fullmatch(TASK_CLASS_PATTERN, name):
                raise ConfigError(f"task class {name!r} must match {TASK_CLASS_PATTERN}")
        if not 0 <= self.pair_explore_bps <= 10_000:
            raise ConfigError("pair_explore_bps must be within 0..10000")
        if self.pairing == "agreement" and self.pair_explore_bps == 0:
            # Without exploration a wrong or poisoned estimate could never be corrected.
            raise ConfigError("agreement pairing refuses to start with VW_PAIR_EXPLORE_BPS at 0")
        if not 0 < self.train_key_share_bps <= 10_000 or self.train_share_min_keys < 2:
            raise ConfigError("train_key_share_bps must be within 1..10000 and train_share_min_keys at least 2")
        if self.train_key_share_bps * self.train_share_min_keys < 10_000:
            raise ConfigError("train_key_share_bps times train_share_min_keys must reach 10000, or no key could count")
        if self.database_url and not self.database_url.startswith((*POSTGRES_SCHEMES, SQLITE_SCHEME)):
            raise ConfigError("the database URL must start with postgres://, postgresql:// or sqlite:///")
        non_negative = (
            "trial_runs_per_ip_per_month", "trial_daily_spend_cap_nano", "pair_min_jobs", "baseline_margin_bps",
            "train_jobs_per_key_per_class_per_day", "train_jobs_per_key_per_class_per_window",
            "train_few_keys_jobs_per_key",
        )  # fmt: skip
        for name in non_negative:
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} must not be negative")
        positive = (
            "max_prompt_chars", "max_expected_chars", "max_body_bytes", "eval_max_items", "trial_eval_max_items",
            "rate_per_key_per_minute", "rate_per_ip_per_minute", "trusted_proxy_hops", "pair_prior_weight",
            "train_window_days",
        )  # fmt: skip
        for name in positive:
            if getattr(self, name) <= 0:
                raise ConfigError(f"{name} must be positive")
        if not 0 < self.answer_wait_seconds <= MAX_ANSWER_WAIT_SECONDS:
            raise ConfigError(
                f"VW_ANSWER_WAIT_SECONDS must be above 0 and at most {MAX_ANSWER_WAIT_SECONDS}: a gateway in front of "
                "the service (AWS API Gateway) cuts requests off at 30 seconds"
            )

    @property
    def database(self) -> str:
        """What `Store` opens: the database URL if one was given, else the SQLite path."""
        return self.database_url or self.db_path

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        """`env` is normally `os.environ`; it is only read."""
        mode = env.get("VW_MODE", "recorded").strip().lower()
        if env.get("VW_MPP_MARGIN_BPS", "").strip():
            raise ConfigError(
                "VW_MPP_MARGIN_BPS is gone: an MPP answer is charged what its job cost at the providers' bids, with no "
                "margin (see the service README, 'Paying with a stock MPP client'). Remove the variable"
            )
        if env.get("VW_TRIAL_RUNS_PER_IP_PER_DAY", "").strip():
            raise ConfigError(
                "VW_TRIAL_RUNS_PER_IP_PER_DAY is gone: trial runs are counted per calendar month. Set "
                "VW_TRIAL_RUNS_PER_IP_PER_MONTH instead and remove the old variable"
            )
        pricing = Pricing(
            low_cost_price=_int(env, "VW_PRICE_LOW_COST_MICRO", Pricing.low_cost_price),
            trusted_price=_int(env, "VW_PRICE_TRUSTED_MICRO", Pricing.trusted_price),
            fee_bps=_int(env, "VW_FEE_BPS", Pricing.fee_bps),
        )
        return cls(
            mode=mode,
            db_path=env.get("VW_DB_PATH", cls.db_path),
            database_url=database_url_from(env),
            pricing=pricing,
            trial_runs_per_ip_per_month=_int(env, "VW_TRIAL_RUNS_PER_IP_PER_MONTH", cls.trial_runs_per_ip_per_month),
            trial_daily_spend_cap_nano=usd_to_nano(env.get("VW_TRIAL_DAILY_SPEND_CAP_USD", "1.00")),
            max_prompt_chars=_int(env, "VW_MAX_PROMPT_CHARS", cls.max_prompt_chars),
            max_body_bytes=_int(env, "VW_MAX_BODY_BYTES", cls.max_body_bytes),
            agent_runs_enabled=_flag(env, "VW_AGENT_RUNS"),
            answer_wait_seconds=_seconds(env, "VW_ANSWER_WAIT_SECONDS", cls.answer_wait_seconds),
            eval_max_items=_int(env, "VW_EVAL_MAX_ITEMS", cls.eval_max_items),
            trial_eval_max_items=_int(env, "VW_TRIAL_EVAL_MAX_ITEMS", cls.trial_eval_max_items),
            task_classes=_list(env.get("VW_TASK_CLASSES", "")) or cls.task_classes,
            pairing=env.get("VW_PAIRING", cls.pairing).strip().lower(),
            pair_explore_bps=_int(env, "VW_PAIR_EXPLORE_BPS", cls.pair_explore_bps),
            pair_min_jobs=_int(env, "VW_PAIR_MIN_JOBS", cls.pair_min_jobs),
            pair_prior_weight=_int(env, "VW_PAIR_PRIOR_WEIGHT", cls.pair_prior_weight),
            baseline_margin_bps=_int(env, "VW_BASELINE_MARGIN_BPS", cls.baseline_margin_bps),
            train_jobs_per_key_per_class_per_day=_int(
                env, "VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_DAY", cls.train_jobs_per_key_per_class_per_day
            ),
            train_key_share_bps=_int(env, "VW_TRAIN_KEY_SHARE_BPS", cls.train_key_share_bps),
            train_share_min_keys=_int(env, "VW_TRAIN_SHARE_MIN_KEYS", cls.train_share_min_keys),
            train_window_days=_int(env, "VW_TRAIN_WINDOW_DAYS", cls.train_window_days),
            train_jobs_per_key_per_class_per_window=_int(
                env, "VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_WINDOW", cls.train_jobs_per_key_per_class_per_window
            ),
            train_few_keys_jobs_per_key=_int(env, "VW_TRAIN_FEW_KEYS_JOBS_PER_KEY", cls.train_few_keys_jobs_per_key),
            rate_per_key_per_minute=_int(env, "VW_RATE_PER_KEY_PER_MINUTE", cls.rate_per_key_per_minute),
            rate_per_ip_per_minute=_int(env, "VW_RATE_PER_IP_PER_MINUTE", cls.rate_per_ip_per_minute),
            cors_origins=_list(env.get("VW_CORS_ORIGINS", "")),
            behind_proxy=_flag(env, "VW_BEHIND_PROXY"),
            trusted_proxy_hops=_int(env, "VW_TRUSTED_PROXY_HOPS", cls.trusted_proxy_hops),
            client_ip_header=env.get("VW_CLIENT_IP_HEADER", "").strip(),
            edge_required=_flag(env, "VW_EDGE_REQUIRED"),
            baseline_low_cost_model=env.get("VW_BASELINE_LOW_COST_MODEL") or None,
            recorded_low_cost_models=_list(env.get("VW_RECORDED_LOW_COST_MODELS", "")),
            live=_live_from_env(env) if mode == "live" else None,
            market=_market_from_env(env) if mode == "market" else None,
            mpp=MppSettings(
                recipient=env.get("VW_MPP_RECIPIENT", "").strip(),
                # In market mode a payment is, unless said otherwise, in the market's token and read through its node.
                currency=env.get("VW_MPP_CURRENCY", "").strip() or (env.get("VW_MARKET_TOKEN", "").strip() if mode == "market" else "") or OUSD,
                chain_id=_int(env, "VW_MPP_CHAIN_ID", MppSettings.chain_id),
                rpc_url=env.get("VW_MPP_RPC_URL", "").strip() or (env.get("VW_MARKET_RPC_URL", "").strip() if mode == "market" else ""),
                realm=env.get("VW_MPP_REALM", MppSettings.realm).strip(),
                signing_key_env=env.get("VW_MPP_SECRET_KEY_ENV", "MPP_SECRET_KEY").strip(),
                challenge_seconds=_int(env, "VW_MPP_CHALLENGE_SECONDS", MppSettings.challenge_seconds),
                auto_refund=env.get("VW_MPP_AUTO_REFUND", "").strip() == "1",
                min_refund=_int(env, "VW_MPP_MIN_REFUND", MppSettings.min_refund),
                refund_daily_cap=usd_to_micro(env.get("VW_MPP_REFUND_DAILY_USD", "50")),
            ),
            benchmark=BenchmarkSettings(
                config_path=env.get("VW_BENCHMARK_CONFIG", "").strip(),
                price_micro=usd_to_micro(env.get("VW_BENCHMARK_PRICE_USD", "0")),
                max_examples=_int(env, "VW_BENCHMARK_MAX_EXAMPLES", BenchmarkSettings.max_examples),
                max_budget_nano=usd_to_nano(env.get("VW_BENCHMARK_MAX_BUDGET_USD", "5")),
                retention_days=_int(env, "VW_BENCHMARK_RETENTION_DAYS", BenchmarkSettings.retention_days),
                unpaid_per_key=_int(env, "VW_BENCHMARK_UNPAID_PER_KEY", BenchmarkSettings.unpaid_per_key),
                free_runs_per_account=_int(env, "VW_BENCHMARK_FREE_RUNS_PER_ACCOUNT", BenchmarkSettings.free_runs_per_account),
                free_daily_spend_nano=usd_to_nano(env.get("VW_BENCHMARK_FREE_DAILY_USD", "25")),
                data_key_env=env.get("VW_BENCHMARK_DATA_KEY_ENV", "VW_BENCHMARK_DATA_KEY").strip(),
                purge_seconds=_int(env, "VW_BENCHMARK_PURGE_SECONDS", BenchmarkSettings.purge_seconds),
            ),
            billing=_billing_from_env(env),
            chat=ChatSettings(
                enabled=_flag(env, "VW_CHAT"),
                fee_bps=_int(env, "VW_CHAT_FEE_BPS", ChatSettings.fee_bps),
                max_turn_micro=usd_to_micro(env.get("VW_CHAT_MAX_TURN_USD", "0.05")),
                max_body_bytes=_int(env, "VW_CHAT_MAX_BODY_BYTES", ChatSettings.max_body_bytes),
                per_key_per_minute=_int(env, "VW_CHAT_PER_KEY_PER_MINUTE", ChatSettings.per_key_per_minute),
                concurrent_per_key=_int(env, "VW_CHAT_CONCURRENT_PER_KEY", ChatSettings.concurrent_per_key),
                failed_per_key_per_hour=_int(env, "VW_CHAT_FAILED_PER_KEY_PER_HOUR", ChatSettings.failed_per_key_per_hour),
                turn_seconds=_seconds(env, "VW_CHAT_TURN_SECONDS", ChatSettings.turn_seconds),
                attempts=_int(env, "VW_CHAT_ATTEMPTS", ChatSettings.attempts),
            ),
            signup=SignupSettings(
                switched_on=env.get("VW_SIGNUP", "1").strip().lower() not in ("0", "false", "no", "off"),
                public_url=env.get("VW_PUBLIC_URL", SignupSettings.public_url).strip().rstrip("/"),
                frontend_url=env.get("VW_FRONTEND_URL", "").strip().rstrip("/"),
                dev_mode=_flag(env, "VW_DEV_MODE"),
                trial_credit_micro=usd_to_micro(env.get("VW_TRIAL_CREDIT_USD", "10")),
                link_seconds=_int(env, "VW_SIGNUP_LINK_SECONDS", SignupSettings.link_seconds),
                per_ip_per_day=_int(env, "VW_SIGNUPS_PER_IP_PER_DAY", SignupSettings.per_ip_per_day),
                daily_trial_grant_micro=usd_to_micro(env.get("VW_TRIAL_CREDIT_DAILY_GRANT_USD", "500")),
                daily_trial_spend_micro=usd_to_micro(env.get("VW_TRIAL_CREDIT_DAILY_SPEND_USD", "100")),
                total_trial_spend_micro=_optional_usd(env, "VW_TRIAL_CREDIT_TOTAL_SPEND_USD"),
                keys_per_account=_int(env, "VW_KEYS_PER_ACCOUNT", SignupSettings.keys_per_account),
                session_seconds=_int(env, "VW_SESSION_SECONDS", SignupSettings.session_seconds),
                denylist_path=env.get("VW_SIGNUP_DENYLIST_FILE", "").strip(),
                mailer=env.get("VW_MAILER", "none").strip().lower(),
                mail_api_url=env.get("VW_MAIL_API_URL", "").strip(),
                mail_api_key_env=env.get("VW_MAIL_API_KEY_ENV", "VW_MAIL_API_KEY").strip(),
                mail_from=env.get("VW_MAIL_FROM", "").strip(),
                mail_reply_to=env.get("VW_MAIL_REPLY_TO", "").strip(),
                google_client_id=env.get("VW_GOOGLE_CLIENT_ID", "").strip(),
                github_client_id=env.get("VW_GITHUB_CLIENT_ID", "").strip(),
                ses_region=env.get("VW_SES_REGION", "").strip(),
            ),
            shadow=ShadowSettings(
                workers=_int(env, "VW_SHADOW_WORKERS", ShadowSettings.workers),
                queue_max=_int(env, "VW_SHADOW_QUEUE_MAX", ShadowSettings.queue_max),
                retention_days=_int(env, "VW_SHADOW_RETENTION_DAYS", ShadowSettings.retention_days),
            ),
        )


def _billing_from_env(env: Mapping[str, str]) -> BillingSettings:
    """`VW_JOB_PRICES` is `class=usd,class=usd`; a class not named there costs `VW_JOB_PRICE_USD`."""
    prices = []
    for part in _list(env.get("VW_JOB_PRICES", "")):
        name, _, value = part.partition("=")
        if not name.strip() or not value.strip():
            raise ConfigError("VW_JOB_PRICES must look like 'arith=0.01,string=0.02'")
        prices.append((name.strip(), usd_to_micro(value)))
    shadow = env.get("VW_SHADOW_PRICE_USD", "").strip()
    return BillingSettings(
        mode=env.get("VW_BILLING", "per_job").strip().lower(),
        job_price_micro=usd_to_micro(env.get("VW_JOB_PRICE_USD", "0.02")),
        class_prices=tuple(prices),
        shadow_price_micro=usd_to_micro(shadow) if shadow else None,
        gas_nano_per_job=usd_to_nano(env.get("VW_GAS_ESTIMATE_USD_PER_JOB", "0")),
        low_balance_bps=_int(env, "VW_LOW_BALANCE_BPS", BillingSettings.low_balance_bps),
        topup_instructions=env.get("VW_TOPUP_INSTRUCTIONS", "").strip() or BillingSettings.topup_instructions,
    )


def _market_from_env(env: Mapping[str, str]) -> MarketConfig:
    address = env.get("VW_MARKET_SETTLEMENT_ADDRESS", "").strip()
    if not address:
        raise ConfigError("market mode needs VW_MARKET_SETTLEMENT_ADDRESS")
    try:
        key_ids = tuple(int(part) for part in _list(env.get("VW_MARKET_OPERATOR_KEY_IDS", "")))
    except ValueError:
        raise ConfigError("VW_MARKET_OPERATOR_KEY_IDS must be a comma-separated list of key ids") from None
    try:
        chains = tuple(int(part) for part in _list(env.get("VW_MARKET_ALLOWED_CHAINS", ""))) or DEFAULT_CHAINS
    except ValueError:
        raise ConfigError("VW_MARKET_ALLOWED_CHAINS must be a comma-separated list of chain ids") from None
    token = env.get("VW_MARKET_TOKEN", OUSD).strip()
    fee_token = env.get("VW_MARKET_FEE_TOKEN", "").strip() or token  # Tempo: gas is paid in a stablecoin
    try:
        daily_gas = int(Decimal(env.get("VW_MARKET_DAILY_GAS_USD", "0").strip() or "0") * 1_000_000)
    except ArithmeticError:
        raise ConfigError("VW_MARKET_DAILY_GAS_USD must be a number of US dollars") from None
    return MarketConfig(
        settlement_address=address,
        backend=env.get("VW_MARKET_BACKEND", "chain").strip().lower(),
        rpc_url=env.get("VW_MARKET_RPC_URL", "").strip(),
        token=env.get("VW_MARKET_TOKEN", OUSD).strip(),
        custodial_key_env=env.get("VW_MARKET_CUSTODIAL_KEY_ENV", "VW_MARKET_CUSTODIAL_KEY").strip(),
        token_key_env=env.get("VW_MARKET_TOKEN_KEY_ENV", "VW_MARKET_TOKEN_KEY").strip(),
        watch_seconds=_int(env, "VW_MARKET_WATCH_SECONDS", 30),
        post_margin=_int(env, "VW_MARKET_POST_MARGIN", 300),
        release=env.get("VW_RELEASE", "").strip()[:40],
        auto_approve=_flag(env, "VW_MARKET_AUTO_APPROVE"),
        cross_family=env.get("VW_MARKET_CROSS_FAMILY", "1").strip().lower() not in ("0", "false", "no", "off"),
        ladder=env.get("VW_MARKET_LADDER", "1").strip().lower() not in ("0", "false", "no", "off"),
        allow_loopback_http=_flag(env, "VW_MARKET_ALLOW_LOOPBACK_HTTP"),
        local_provider_endpoints=_list(env.get("VW_MARKET_LOCAL_PROVIDER_ENDPOINTS", "")),
        flush_inline=env.get("VW_MARKET_FLUSH_INLINE", "1").strip().lower() not in ("0", "false", "no", "off"),
        reveal_window=_int(env, "VW_MARKET_REVEAL_WINDOW", 120),
        trial_fanout=_int(env, "VW_MARKET_TRIAL_FANOUT", 5),
        max_fee_bps=_int(env, "VW_MARKET_MAX_FEE_BPS", 200),
        memory_fee_bps=_int(env, "VW_MARKET_MEMORY_FEE_BPS", 200),
        jobs_per_ip_per_minute=_int(env, "VW_MARKET_JOBS_PER_IP_PER_MINUTE", 20),
        operator_key_ids=key_ids,
        operator_callers=_list(env.get("VW_MARKET_OPERATOR_CALLERS", "")),
        stats_cache_seconds=_int(env, "VW_MARKET_STATS_CACHE_SECONDS", 60),
        custodial_kms_key=env.get("VW_MARKET_CUSTODIAL_KMS_KEY", "").strip(),
        relayer_key_env=env.get("VW_MARKET_RELAYER_KEY_ENV", "VW_MARKET_RELAYER_KEY").strip(),
        relayer_kms_key=env.get("VW_MARKET_RELAYER_KMS_KEY", "").strip(),
        chain_id=_int(env, "VW_MARKET_CHAIN_ID", 0),
        allowed_chains=chains,
        allow_mainnet=_flag(env, "VW_MARKET_ALLOW_MAINNET"),
        send=_flag(env, "VW_MARKET_SEND"),
        renew_lock=_flag(env, "VW_MARKET_RENEW_LOCK"),
        send_seconds=_int(env, "VW_MARKET_SEND_SECONDS", 10),
        fee_token="" if fee_token.lower() == "none" else fee_token,
        max_fee_per_gas=_int(env, "VW_MARKET_MAX_FEE_PER_GAS", 0),
        max_priority_fee_per_gas=_int(env, "VW_MARKET_MAX_PRIORITY_FEE_PER_GAS", 0),
        max_gas=_int(env, "VW_MARKET_MAX_GAS", MAX_GAS_PER_TRANSACTION),
        daily_gas_usd_micro=daily_gas,
        stuck_seconds=_int(env, "VW_MARKET_STUCK_SECONDS", 60),
        send_attempts=_int(env, "VW_MARKET_SEND_ATTEMPTS", 3),
    )


def _live_from_env(env: Mapping[str, str]) -> LiveSettings:
    """Refuses to build live settings without both daily spend caps, model prices and a key."""
    caps = {}
    for name in ("VW_LIVE_DAILY_SPEND_CAP_USD", "VW_LIVE_KEY_DAILY_SPEND_CAP_USD"):
        raw = env.get(name, "").strip()
        if not raw:
            raise ConfigError(f"live mode refuses to start: {name} is not set")
        caps[name] = usd_to_nano(raw)
        if caps[name] <= 0:
            raise ConfigError(f"live mode refuses to start: {name} must be above zero")
    daily_cap = caps["VW_LIVE_DAILY_SPEND_CAP_USD"]
    required = (
        "VW_LIVE_BASE_URL", "VW_LIVE_API_KEY", "VW_LIVE_LOW_COST_MODELS", "VW_LIVE_TRUSTED_MODEL",
        "VW_LIVE_LOW_COST_USD_PER_MTOK_IN", "VW_LIVE_LOW_COST_USD_PER_MTOK_OUT",
        "VW_LIVE_TRUSTED_USD_PER_MTOK_IN", "VW_LIVE_TRUSTED_USD_PER_MTOK_OUT",
    )  # fmt: skip
    missing = [name for name in required if not env.get(name, "").strip()]
    if missing:
        raise ConfigError(f"live mode refuses to start: missing {', '.join(missing)}")
    models = _list(env["VW_LIVE_LOW_COST_MODELS"])
    trusted = env["VW_LIVE_TRUSTED_MODEL"].strip()
    if len(set(models)) < 2 or len(set(models)) != len(models) or trusted in models:
        raise ConfigError("live mode needs at least two distinct low-cost models and a different trusted model")
    request_cap = usd_to_nano(env.get("VW_LIVE_REQUEST_SPEND_CAP_USD", "0.05"))
    if request_cap <= 0:
        raise ConfigError("VW_LIVE_REQUEST_SPEND_CAP_USD must be above zero")
    return LiveSettings(
        base_url=env["VW_LIVE_BASE_URL"].strip(),
        api_key=env["VW_LIVE_API_KEY"].strip(),
        low_cost_models=models,
        trusted_model=trusted,
        daily_spend_cap_nano=daily_cap,
        key_daily_spend_cap_nano=caps["VW_LIVE_KEY_DAILY_SPEND_CAP_USD"],
        request_spend_cap_nano=request_cap,
        low_cost_in_nano_per_mtok=usd_to_nano(env["VW_LIVE_LOW_COST_USD_PER_MTOK_IN"]),
        low_cost_out_nano_per_mtok=usd_to_nano(env["VW_LIVE_LOW_COST_USD_PER_MTOK_OUT"]),
        trusted_in_nano_per_mtok=usd_to_nano(env["VW_LIVE_TRUSTED_USD_PER_MTOK_IN"]),
        trusted_out_nano_per_mtok=usd_to_nano(env["VW_LIVE_TRUSTED_USD_PER_MTOK_OUT"]),
        max_tokens=_int(env, "VW_LIVE_MAX_TOKENS", LiveSettings.max_tokens),
    )


def database_url_from(env: Mapping[str, str]) -> str:
    """VW_DATABASE_URL, else the DATABASE_URL that managed platforms inject, else "" (SQLite at VW_DB_PATH)."""
    return env.get("VW_DATABASE_URL", "").strip() or env.get("DATABASE_URL", "").strip()


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None


def _optional_usd(env: Mapping[str, str], name: str) -> int | None:
    """Micro-dollars, or None when the variable is empty or unset."""
    raw = env.get(name, "").strip()
    return None if not raw else usd_to_micro(raw)


def _seconds(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(Decimal(raw))
    except InvalidOperation:
        raise ConfigError(f"{name} must be a number of seconds, got {raw!r}") from None
    return value


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _list(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())
