"""All configuration in one place, including the placeholder pricing.

Settings are built from the environment the process was started with (`Settings.from_env`). This
module never reads a file and never writes to the environment. Tests build `Settings` directly.

Units: prices, charges and credit are integer micro-dollars (1 USD = 1_000_000), the same 6-decimal
unit the client backend uses. Real model cost is far below one micro-dollar per call, so it is
tracked in integer nano-dollars (1 USD = 1_000_000_000).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from vw_client.model import MAX_FEE_BPS, all_in

MICRO = 1_000_000
NANO = 1_000_000_000
MODES = ("recorded", "live")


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
    daily_spend_cap_nano: int
    request_spend_cap_nano: int
    low_cost_in_nano_per_mtok: int  # nano-dollars per million prompt tokens
    low_cost_out_nano_per_mtok: int
    trusted_in_nano_per_mtok: int
    trusted_out_nano_per_mtok: int
    max_tokens: int = 1024
    timeout_seconds: float = 60.0


@dataclass(frozen=True)
class Settings:
    mode: str = "recorded"
    db_path: str = "vw_service.sqlite3"
    pricing: Pricing = field(default_factory=Pricing)
    # Trial (no key) limits.
    trial_runs_per_ip_per_day: int = 5
    trial_daily_spend_cap_nano: int = NANO  # 1.00 USD of real model cost per UTC day
    # Request limits.
    max_prompt_chars: int = 4000
    max_expected_chars: int = 500
    max_body_bytes: int = 512 * 1024
    eval_max_items: int = 50
    max_task_classes: int = 64
    # Fixed one-minute windows.
    rate_per_key_per_minute: int = 120
    rate_per_ip_per_minute: int = 60
    # Network placement.
    cors_origins: tuple[str, ...] = ()
    behind_proxy: bool = False
    trusted_proxy_hops: int = 1
    # Which low-cost model stands for "one low-cost model alone" in evaluations. None: first of the pool.
    baseline_low_cost_model: str | None = None
    # Recorded mode only: which recorded models form the low-cost pool. Empty: the client replay's pool of three.
    recorded_low_cost_models: tuple[str, ...] = ()
    live: LiveSettings | None = None

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ConfigError(f"VW_MODE must be one of {MODES}, got {self.mode!r}")
        if self.mode == "live" and self.live is None:
            raise ConfigError("live mode needs the VW_LIVE_* settings, including VW_LIVE_DAILY_SPEND_CAP_USD")
        for name in ("trial_runs_per_ip_per_day", "trial_daily_spend_cap_nano"):
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} must not be negative")
        positive = (
            "max_prompt_chars", "max_expected_chars", "max_body_bytes", "eval_max_items", "max_task_classes",
            "rate_per_key_per_minute", "rate_per_ip_per_minute", "trusted_proxy_hops",
        )  # fmt: skip
        for name in positive:
            if getattr(self, name) <= 0:
                raise ConfigError(f"{name} must be positive")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        """`env` is normally `os.environ`; it is only read."""
        mode = env.get("VW_MODE", "recorded").strip().lower()
        pricing = Pricing(
            low_cost_price=_int(env, "VW_PRICE_LOW_COST_MICRO", Pricing.low_cost_price),
            trusted_price=_int(env, "VW_PRICE_TRUSTED_MICRO", Pricing.trusted_price),
            fee_bps=_int(env, "VW_FEE_BPS", Pricing.fee_bps),
        )
        return cls(
            mode=mode,
            db_path=env.get("VW_DB_PATH", cls.db_path),
            pricing=pricing,
            trial_runs_per_ip_per_day=_int(env, "VW_TRIAL_RUNS_PER_IP_PER_DAY", cls.trial_runs_per_ip_per_day),
            trial_daily_spend_cap_nano=usd_to_nano(env.get("VW_TRIAL_DAILY_SPEND_CAP_USD", "1.00")),
            max_prompt_chars=_int(env, "VW_MAX_PROMPT_CHARS", cls.max_prompt_chars),
            max_body_bytes=_int(env, "VW_MAX_BODY_BYTES", cls.max_body_bytes),
            eval_max_items=_int(env, "VW_EVAL_MAX_ITEMS", cls.eval_max_items),
            rate_per_key_per_minute=_int(env, "VW_RATE_PER_KEY_PER_MINUTE", cls.rate_per_key_per_minute),
            rate_per_ip_per_minute=_int(env, "VW_RATE_PER_IP_PER_MINUTE", cls.rate_per_ip_per_minute),
            cors_origins=_list(env.get("VW_CORS_ORIGINS", "")),
            behind_proxy=_flag(env, "VW_BEHIND_PROXY"),
            trusted_proxy_hops=_int(env, "VW_TRUSTED_PROXY_HOPS", cls.trusted_proxy_hops),
            baseline_low_cost_model=env.get("VW_BASELINE_LOW_COST_MODEL") or None,
            recorded_low_cost_models=_list(env.get("VW_RECORDED_LOW_COST_MODELS", "")),
            live=_live_from_env(env) if mode == "live" else None,
        )


def _live_from_env(env: Mapping[str, str]) -> LiveSettings:
    """Refuses to build live settings without a daily spend cap, model prices and a key."""
    cap = env.get("VW_LIVE_DAILY_SPEND_CAP_USD", "").strip()
    if not cap:
        raise ConfigError("live mode refuses to start: VW_LIVE_DAILY_SPEND_CAP_USD is not set")
    daily_cap = usd_to_nano(cap)
    if daily_cap <= 0:
        raise ConfigError("live mode refuses to start: VW_LIVE_DAILY_SPEND_CAP_USD must be above zero")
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
        request_spend_cap_nano=request_cap,
        low_cost_in_nano_per_mtok=usd_to_nano(env["VW_LIVE_LOW_COST_USD_PER_MTOK_IN"]),
        low_cost_out_nano_per_mtok=usd_to_nano(env["VW_LIVE_LOW_COST_USD_PER_MTOK_OUT"]),
        trusted_in_nano_per_mtok=usd_to_nano(env["VW_LIVE_TRUSTED_USD_PER_MTOK_IN"]),
        trusted_out_nano_per_mtok=usd_to_nano(env["VW_LIVE_TRUSTED_USD_PER_MTOK_OUT"]),
        max_tokens=_int(env, "VW_LIVE_MAX_TOKENS", LiveSettings.max_tokens),
    )


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _list(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())
