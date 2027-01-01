"""Run a reference provider from a config file.

    python -m vw_client.provider_cli check    --config provider.json   # build everything, start nothing
    python -m vw_client.provider_cli serve    --config provider.json   # serve the provider protocol
    python -m vw_client.provider_cli register --config provider.json   # sign and POST the registration

`init`, `probe`, `earnings` and `withdraw` are described in `provider_setup.py`; `vw-provider` is this
program's installed name. The config names environment variables; it never holds a secret itself:

    {
      "key_env": "VW_PROVIDER_KEY",              provider signing key (commit, reveal, quotes, registration),
                                                 or instead "kms_key": a KMS key id, alias or ARN (signers.py)
      "allow_mainnet": false,                    true to run on Tempo mainnet (4217); testnet and local otherwise
      "chain_id": 42431,
      "settlement": "0x...",                     the WorkSettlement proxy
      "token": "0x20c0000000000000000000006a37da5c996874be",
      "fee_bps": 200,                            the contract's fee, to gross bids up
      "task_classes": ["arith", "string", "trace"],
      "roles": ["low_cost"],                     or ["mid"] or ["trusted"]: those two need the contract owner to
                                                 put the address on the mid or the trusted allowlist
      "family": "openai",                        the vendor family of the model
      "listen": {"host": "127.0.0.1", "port": 8101},
      "public_endpoint": "https://provider.example.com",
      "relayer": "https://relayer.example.com",
      "rpc_url_env": "VW_PROVIDER_RPC_URL",      NAME of the variable holding a JSON-RPC URL (read-only use),
                                                 or instead "rpc_url": a public node's URL, which is no secret
      "secrets_file": "provider-secrets.json",   optional: a JSON object beside the config, mode 600, with values
                                                 for the variables named here that the environment does not set
      "limits_per_caller": {"new_jobs_per_minute": 120, "max_open_exposure": 5000000, "max_open_jobs": 500},
      "bid": {"margin_bps": 2000},
      "access": { ... one of the three below ... }
    }

    access, bought over MPP (a wrapped provider). All three limits are required; without them it refuses to start:
      {"kind": "mpp", "service": "openrouter", "model": "openai/gpt-oss-120b", "intent": "charge",
       "max_tokens": 1024, "payer_key_env": "TEMPO_PRIVATE_KEY", "root_account": null,
       "limits": {"daily_cap": 2000000, "per_call_max": 20000, "session_deposit_cap": 1000000},
       "url": "https://...",                     the chat endpoint of a service the directory does not list;
                                                 "service" is then any name for it
       "token_field": "max_completion_tokens",   for a service that does not take "max_tokens"
       "nonce_header": "X-...",                  a header that service wants a new random value in every time
       "quote_at_start": true}                   with no recorded 402 quote for the request, read the live one
                                                 once at start (unpaid) to seed the bid; else it starts from
                                                 per_call_max until the first paid call in any task class
    access, an OpenAI-compatible endpoint, with an API key if it needs one (leave api_key_env out if not):
      {"kind": "openai", "base_url": "https://...", "api_key_env": "UPSTREAM_API_KEY", "model": "...",
       "usd_per_mtok_in": 0.09, "usd_per_mtok_out": 0.36, "max_tokens": 1024,
       "bare_answer": true}                      also take a reply that is only the answer, without the ANSWER:
                                                 line the model is told to end with: small models leave it out
    access, recorded answers (costs nothing, for trials):
      {"kind": "recorded", "model": "openai-gpt-oss-120b"}

Before any model call the provider reads the settlement contract through that RPC URL (`eth_call`
only) and refuses a job unless the caller's signed authorization is valid, the caller's credit covers
the budget and is locked until the job's expiry, the trusted provider is on the contract's allowlist
(and, when this provider is the job's mid provider, that it is on the contract's mid allowlist), the
fee is within the job's maximum and the nonce is unused. Without an RPC URL it refuses to start;
`"allow_unfunded_jobs": true` skips the check and is for tests and recorded answers only. Requests are
accepted only with the access token the provider put into its signed registration, so only relayers it
registered with can give it work; set `"access_token_env"` to keep the token across restarts.

`intent` is "charge" (the default: one on-chain payment per model call, each visible on Tempo) or
"session" (a channel: two transactions per session, vouchers off-chain in between). Limits are in
base units of the 6-decimal payment token. `"currencies"` lists the tokens the provider pays in (OUSD
and USDC.e by default); a session's deposit, and the total its vouchers may authorize, is at most
`session_deposit_cap`; a channel within `per_call_max` of that total is closed cooperatively before
the next call, which opens a new one. `"channel_store"` names a file that keeps an open session
channel across restarts; without it a restart opens a new channel and the old deposit stays locked
until closed. `GET /v1/provider` answers 503 while no call can be bought (an open breaker, the daily
cap reached, or a spent channel that cannot be replaced).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .bids import BidPolicy, StandingBid
from .chat import ChatTerms
from .provider_server import (
    JobCheck,
    Limits,
    ModelAccess,
    OpenAICompatibleAccess,
    ProviderNode,
    RecordedAccess,
    create_provider_app,
)
from .provider_setup import (
    DEFAULT_API,
    SetupError,
    approval,
    check_endpoint,
    init,
    load_config,
    probe,
    usd,
    usd_units,
    wallet_balance,
    withdraw,
)
from .settlement import Domain, from_hex, to_hex
from .settlement_backend import RpcError, SettlementError
from .signers import KmsSigner, LocalSigner, Signer, SignerError

DEFAULT_MAX_TOKENS = 1024


class ConfigError(Exception):
    pass


def _need(config: Mapping[str, Any], name: str) -> Any:
    if name not in config or config[name] in (None, ""):
        raise ConfigError(f"the config needs {name!r}")
    return config[name]


def secret_from(env: Mapping[str, str], name: str, what: str) -> str:
    """The value of the environment variable `name`. The value is never printed or logged."""
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"refusing to start: the environment variable {name} ({what}) is not set")
    return value


def recorded_table(model: str) -> tuple[dict[str, tuple[str, int]], int]:
    """prompt -> (answer, cost in nano-dollars) for one recorded model, and its mean cost."""
    from .replay import DEFAULT_CALLS, load_calls, load_task_records

    if not DEFAULT_CALLS.exists():
        raise ConfigError("the recorded model calls are not on this machine (see AGENT_ECONOMY_DIR)")
    try:
        calls = load_calls(DEFAULT_CALLS, (model,))
    except KeyError:
        raise ConfigError(f"no recorded calls for model {model!r}") from None
    answers, usd = calls.answers[model], calls.usd[model]
    records = load_task_records(DEFAULT_CALLS.resolve().parent.parent, max(answers, default=-1) + 1)
    if not answers or records is None:
        raise ConfigError(f"no recorded calls or task prompts for model {model!r}")
    table = {records[task].prompt: (answers[task], round(usd.get(task, 0.0) * 1e9)) for task in answers if task in records}
    return table, sum(cost for _, cost in table.values()) // max(len(table), 1)


def live_quote(service: Any, http: Any = None) -> int | None:
    """The amount the upstream's 402 names for one request of this provider's shape, in base units: one unpaid
    POST (`mpp_directory.quote`, which carries no credential and cannot pay). The largest amount among the
    offers of the provider's intent in one of its currencies; None when the service cannot be read or offers
    none of them."""
    from .mpp_directory import DirectoryError, quote

    try:
        offers = quote(service.url, service.body("Reply with OK."), http)
    except DirectoryError:
        return None
    amounts = []
    for offer in offers:
        request = offer.get("request") or {}
        amount, currency = str(request.get("amount", "")), str(request.get("currency", "")).lower()
        if offer.get("intent") == service.intent and currency in service.currencies and amount.isdigit() and int(amount) > 0:
            amounts.append(int(amount))
    return max(amounts) if amounts else None


def build_access(
    access: Mapping[str, Any], env: Mapping[str, str], ledger: Any = None, quote_live: Any = None
) -> tuple[ModelAccess, int, str]:
    """The model access of a config, its starting cost estimate per call in nano-dollars, and whether
    the provider is `wrapped` (buys over MPP) in the operator's own description. `quote_live(service)`,
    used only when no 402 quote is recorded for the request and the access says `"quote_at_start": true`,
    reads the upstream's current quote (`live_quote`; tests pass their own)."""
    kind = _need(access, "kind")
    max_tokens = int(access.get("max_tokens", DEFAULT_MAX_TOKENS))
    if kind == "recorded":
        table, mean_cost = recorded_table(str(_need(access, "model")))
        return RecordedAccess(table), mean_cost, "recorded"
    if kind == "openai":
        price_in, price_out = float(_need(access, "usd_per_mtok_in")), float(_need(access, "usd_per_mtok_out"))
        # A local model server needs no key.
        key = secret_from(env, str(access["api_key_env"]), "the upstream API key") if access.get("api_key_env") else ""
        model_access = OpenAICompatibleAccess(
            base_url=str(_need(access, "base_url")), api_key=key, model=str(_need(access, "model")),
            in_nano_per_mtok=round(price_in * 1e9), out_nano_per_mtok=round(price_out * 1e9), max_tokens=max_tokens,
            bare=access.get("bare_answer") is True,
        )  # fmt: skip
        return model_access, round((200 * price_in + max_tokens / 4 * price_out) * 1e3), "openai"
    if kind != "mpp":
        raise ConfigError("access.kind must be 'mpp', 'openai' or 'recorded'")
    from .mpp_access import (
        OUSD,
        USDC_E,
        MppAccess,
        SessionChannels,
        SpendLedger,
        SpendLimits,
        UpstreamService,
        tempo_methods,
        tempo_session,
    )
    from .mpp_directory import Directory, DirectoryError, quoted_amount

    limits_raw = access.get("limits") or {}
    try:
        caps: list[Any] = [limits_raw.get(name) for name in ("daily_cap", "per_call_max", "session_deposit_cap")]
        # Refuses anything but three positive integers; chat turns are paid only with a chat ceiling set.
        limits = SpendLimits(caps[0], caps[1], caps[2], limits_raw.get("chat_daily_cap", 0))
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from None
    name, shape = str(_need(access, "service")), str(access.get("shape", "openai"))
    intent = str(access.get("intent", "charge"))
    url = str(access.get("url") or "")
    if not url:
        try:
            listed = Directory.load(access.get("directory_file")).get(name)
        except DirectoryError as error:
            raise ConfigError(str(error)) from None
        endpoint = listed.endpoint("messages" if shape == "anthropic" else "chat")
        if endpoint is None:
            raise ConfigError(f"service {listed.id} lists no endpoint of that shape")
        if intent not in listed.intents:
            raise ConfigError(f"service {listed.id} does not list the {intent} intent (it lists {listed.intents})")
        url = listed.url + endpoint.path
    model = str(_need(access, "model"))
    currencies = access.get("currencies", [OUSD, USDC_E])
    if (
        not isinstance(currencies, list) or not currencies
        or not all(isinstance(c, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", c) for c in currencies)
    ):  # fmt: skip
        raise ConfigError("access.currencies must be a non-empty list of token addresses")
    extra = access.get("request_extra") or {}
    if not isinstance(extra, dict):
        raise ConfigError("access.request_extra must be an object of extra request fields")
    bare = access.get("bare_answer", False)
    if not isinstance(bare, bool):
        raise ConfigError("access.bare_answer must be true or false")
    try:
        service = UpstreamService(
            service=name, url=url, model=model, intent=intent, max_tokens=max_tokens,
            token_field=str(access.get("token_field", "max_tokens")),
            nonce_header=str(access.get("nonce_header") or ""), shape=shape, chain_id=int(access.get("chain_id", 4217)), currencies=tuple(c.lower() for c in currencies),
            extra=tuple(sorted(extra.items())), bare_answer=bare,
        )  # fmt: skip
    except ValueError as error:
        raise ConfigError(str(error)) from None
    key_env = str(access.get("payer_key_env", "TEMPO_PRIVATE_KEY"))
    secret_from(env, key_env, "the payer wallet key or Tempo access key")  # presence only; pympp reads it
    channels: SessionChannels | None = None
    try:
        if intent == "session":
            channels = tempo_session(service, limits, key_env=key_env, channel_store=access.get("channel_store") or None)
            methods = [channels.client_method]
        else:
            methods = tempo_methods(service, limits, key_env=key_env, root_account=access.get("root_account"))
    except ValueError as error:
        raise ConfigError(str(error)) from None
    quoted = quoted_amount(name, model, max_tokens, intent)
    if quoted is None and access.get("quote_at_start") is True:
        # No recorded quote: read the upstream's 402 for this request once, unpaid. Without it the bid would
        # start from the per-call limit and stay there until the first paid call in some task class.
        quoted = (quote_live or live_quote)(service)
    # Starting estimate: the 402 quote for this request when there is one (never above the per-call limit,
    # which the provider could not pay anyway), else the per-call limit.
    start_nano = (min(quoted, limits.per_call_max) if quoted is not None else limits.per_call_max) * 1_000
    return MppAccess(service, methods, ledger or SpendLedger(limits), channels=channels), start_nano, "mpp"


def chain_reader(config: Mapping[str, Any], env: Mapping[str, str], rpc: Any = None) -> tuple[Any, Any]:
    """A read-only view of the settlement contract (`eth_call`, `eth_getLogs`), and the RPC function.
    The node behind the URL must be on the configured chain, and that chain must be 31337 or 42431, or
    mainnet (4217) when the config says `"allow_mainnet": true`."""
    from .settlement_backend import ALLOWED_CHAIN_IDS, TEMPO_MAINNET, ChainSettlement, SettlementError, http_rpc

    allowed = (*ALLOWED_CHAIN_IDS, TEMPO_MAINNET) if config.get("allow_mainnet") is True else ALLOWED_CHAIN_IDS

    if rpc is None:
        url = config.get("rpc_url") or secret_from(env, str(_need(config, "rpc_url_env")), "the JSON-RPC URL")
        rpc = http_rpc(str(url))
    try:
        reader = ChainSettlement(rpc, from_hex(str(_need(config, "settlement")), 20), allowed_chain_ids=allowed)
    except SettlementError as error:
        raise ConfigError(f"refusing to start: {error}") from None
    except Exception as error:  # noqa: BLE001 - an unreachable node; the URL may hold a key, so it is not printed
        raise ConfigError(f"refusing to start: the RPC node cannot be read ({type(error).__name__})") from None
    if reader.chain_id != int(_need(config, "chain_id")):
        raise ConfigError("refusing to start: the RPC node is on another chain than the config says")
    return reader, rpc


def provider_signer(config: Mapping[str, Any], env: Mapping[str, str], kms_client: Any = None) -> Signer:
    """The provider's key: in AWS KMS when the config names `kms_key`, else the local key in the variable
    `key_env` names. One or the other."""
    kms_key = str(config.get("kms_key") or "")
    if kms_key and config.get("key_env"):
        raise ConfigError("refusing to start: the config names both key_env and kms_key")
    if kms_key:
        try:
            return KmsSigner(kms_key, kms_client)
        except SignerError as error:
            raise ConfigError(f"refusing to start: {error}") from None
    return LocalSigner(secret_from(env, str(_need(config, "key_env")), "the provider signing key"))


def build_node(config: Mapping[str, Any], env: Mapping[str, str], ledger: Any = None, rpc: Any = None) -> ProviderNode:
    """`rpc` replaces the JSON-RPC connection, for tests."""
    signer = provider_signer(config, env)
    settlement = from_hex(str(_need(config, "settlement")), 20)
    domain = Domain(int(_need(config, "chain_id")), settlement)
    unfunded = config.get("allow_unfunded_jobs") is True
    funds_check = outcome_source = trusted_window = simulate = None
    if not unfunded or rpc is not None or config.get("rpc_url_env") or config.get("rpc_url"):
        if rpc is None and not config.get("rpc_url_env") and not config.get("rpc_url"):
            raise ConfigError(
                "refusing to start: the config needs 'rpc_url_env' so that jobs can be checked against the "
                "settlement contract before any model call ('allow_unfunded_jobs': true is for tests only)"
            )
        reader, rpc = chain_reader(config, env, rpc)
        funds_check = None if unfunded else JobCheck(reader)
        trusted_window = reader.trusted_window

        def simulate(sender: Any, data: bytes) -> str:
            from .settlement_backend import SettlementError

            try:
                return f"passes now, about {reader.unsent(data, sender).gas} gas"
            except SettlementError as error:
                return f"FAILS now: {error}"

        def outcome_source(job_key: bytes) -> Any:
            """The job's `JobSettled` event, or None when the contract has not settled it. Raises when the
            chain cannot be read: that says nothing about the job, and must not count as "not paid"."""
            from .caller import JOB_SETTLED_TOPIC, decode_job_settled

            # Public nodes refuse a query over more than 100,000 blocks (about 14 hours on Tempo). A job is
            # looked up from its reveal until it settles or expires, which is well within that.
            latest = int(rpc("eth_blockNumber", []), 16)
            query = {"address": to_hex(settlement), "topics": [to_hex(JOB_SETTLED_TOPIC), to_hex(job_key)],
                     "fromBlock": hex(max(0, latest - reader.log_lookback_blocks)), "toBlock": hex(latest)}  # fmt: skip
            logs = [log for log in rpc("eth_getLogs", [query]) if from_hex(log["address"], 20) == settlement]
            return decode_job_settled(logs[0]) if logs else None

    token_env = config.get("access_token_env")
    access, start_nano, _ = build_access(_need(config, "access"), env, ledger)
    policy = BidPolicy(**(config.get("bid") or {}))
    try:
        chat = config.get("chat")
        if chat is not None and not isinstance(chat, dict):
            raise ConfigError("'chat' must be an object: {\"tools\": true, \"max_tokens\": 4096, \"margin_bps\": 2000}")
        chat_access = None
        if chat is not None and config["access"].get("kind") == "mpp":
            # Its own connection, paid by charge: a long turn then keeps no job waiting, and no voucher of a
            # session channel is signed by two calls at once. The spending limits are the same ledger's.
            own = dict(config["access"]) | {"intent": "charge", "quote_at_start": False}
            own.pop("channel_store", None)
            chat_access, _, _ = build_access(own, env, ledger if ledger is not None else getattr(access, "ledger", None))
        return ProviderNode(
            chat=ChatTerms(**chat) if chat is not None else None, chat_access=chat_access,  # type: ignore[arg-type]
            signer=signer, domain=domain, token=from_hex(str(_need(config, "token")), 20),
            task_classes=tuple(_need(config, "task_classes")), roles=tuple(_need(config, "roles")),
            family=str(_need(config, "family")), access=access,
            name=str(config.get("name") or ""), model=str(config.get("model") or config["access"].get("model") or ""),
            bid=StandingBid(int(config.get("fee_bps", 200)), start_nano, policy),
            funds_check=funds_check, allow_unfunded_jobs=unfunded, outcome_source=outcome_source,
            limits=Limits(**(config.get("limits_per_caller") or {})),
            access_token=secret_from(env, str(token_env), "the relayer access token") if token_env else None,
            trusted_window=trusted_window, simulate=simulate, watch_margin=int(config.get("watch_margin_seconds", 300)),
            on_alert=lambda alert: print("\n" + "!" * 100 + f"\n{alert.text()}\n" + "!" * 100, file=sys.stderr, flush=True),
        )  # fmt: skip
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from None


def serve_in_thread(app: Any, host: str = "127.0.0.1", port: int = 0) -> tuple[Any, threading.Thread, str]:
    """Starts the provider app under uvicorn in a daemon thread. Returns the server, the thread, the URL."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the provider server did not start")
        time.sleep(0.01)
    bound = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, f"http://{host}:{bound}"


def watch_in_thread(node: ProviderNode, interval: float = 15.0) -> threading.Event:
    """Runs the node's watcher duty every `interval` seconds in a daemon thread. Set the event to stop it."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            try:
                node.watch()
                node.refresh()  # while the job's event is still within reach of the node's log queries
            except Exception as error:  # noqa: BLE001 - the watcher must outlive one bad pass
                print(f"WATCHER ERROR ({type(error).__name__}): unsettled jobs are not being watched", file=sys.stderr)

    threading.Thread(target=loop, daemon=True, name="vw-provider-watcher").start()
    return stop


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vw-provider", description="Run a provider and get paid per agreed answer.")
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("init", help="write provider.json and a new key for an OpenAI-compatible model")
    new.add_argument("--name", required=True, help="your name or your company's, as the market's list shows it")
    new.add_argument("--model", required=True, help="the model's name at the endpoint; the market's list shows it")
    new.add_argument("--base-url", required=True, help="the OpenAI-compatible endpoint, up to and including /v1")
    new.add_argument("--family", required=True, help="who made the model: qwen, meta, mistral, openai, ...")
    new.add_argument("--price-usd", required=True, help="the least you accept for a paid answer, for example 0.0005")
    new.add_argument("--public-endpoint", required=True, help="the https URL under which the market reaches `serve`")
    new.add_argument("--api-key-env", help="the NAME of the variable with the endpoint's API key, if it needs one")
    new.add_argument("--usd-per-mtok-in", type=float, default=0.0, help="what a million input tokens cost you")
    new.add_argument("--usd-per-mtok-out", type=float, default=0.0, help="what a million output tokens cost you")
    new.add_argument("--port", type=int, default=8101)
    new.add_argument("--rpc-url", help="a Tempo node; default: the public one")
    new.add_argument("--api", default=DEFAULT_API)
    new.add_argument("--dir", type=Path, default=Path("."))
    for name, text in (
        ("check", "build everything, start nothing"),
        ("probe", "ask the model five questions with known answers"),
        ("serve", "serve the provider protocol"),
        ("register", "check the public endpoint, then sign and send the registration"),
        ("earnings", "approval, credit at the contract, wallet balance"),
        ("withdraw", "move earnings from the contract to an address"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--config", type=Path, default=Path("provider.json"))
        if name == "withdraw":
            command.add_argument("--to", required=True)
            command.add_argument("--amount-usd", help="default: everything but the last base unit")
            command.add_argument("--yes", action="store_true", help="send the transaction")
    return parser


def _init(args: argparse.Namespace) -> int:
    config, held, address = init(
        args.dir, api=args.api, name=args.name, model=args.model, base_url=args.base_url, family=args.family, price_usd=args.price_usd,
        public_endpoint=args.public_endpoint, api_key_env=args.api_key_env, usd_per_mtok_in=args.usd_per_mtok_in,
        usd_per_mtok_out=args.usd_per_mtok_out, port=args.port, rpc_url=args.rpc_url,
    )  # fmt: skip
    print(f"provider address {address}\nwrote {config} and {held}")
    print(f"back up {held}: its key owns everything this provider earns")
    print("next: vw-provider probe, then vw-provider serve, then (in another terminal) vw-provider register")
    return 0


def main(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if env is None else env
    try:
        if args.command == "init":
            return _init(args)
        config, env = load_config(args.config, env)
        if args.command in ("earnings", "withdraw"):  # these need the key and the chain, not the model
            signer, token = provider_signer(config, env), from_hex(str(_need(config, "token")), 20)
            reader, rpc = chain_reader(config, env)
            if args.command == "withdraw":
                amount = usd_units(args.amount_usd) if args.amount_usd else None
                withdraw(rpc, reader, signer, token, args.to, amount, args.yes)
                return 0
            print(f"provider {to_hex(signer.address)}: {approval(str(_need(config, 'relayer')), to_hex(signer.address))}")
            print(f"earned, held by the contract: {usd(reader.credit_of(token, signer.address))}")
            print(f"in the provider's wallet:     {usd(wallet_balance(rpc, token, signer.address))}")
            return 0
        node = build_node(config, env)
        info = node.info().to_json()
        if args.command == "register":
            endpoint = str(_need(config, "public_endpoint")).rstrip("/")
            check_endpoint(endpoint, info, node.access_token, node.task_classes[0])
    except (OSError, ValueError, TypeError, ConfigError, SetupError, SettlementError, RpcError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if config.get("allow_unfunded_jobs") is True:
        print("WARNING: allow_unfunded_jobs is set: jobs are NOT checked against the contract", file=sys.stderr)
    if args.command == "check":
        print(json.dumps({"provider": info, "bids": {c: node.bid.price(c) for c in node.task_classes}}, indent=1))
        return 0
    if args.command == "probe":
        return 0 if probe(node.access) else 1
    if args.command == "register":
        import httpx

        response = httpx.post(
            str(_need(config, "relayer")).rstrip("/") + "/v1/providers", json=node.registration(endpoint).to_json(), timeout=60
        )
        print(response.status_code, response.text)
        return 0 if response.status_code == 201 else 1
    import uvicorn

    listen = config.get("listen") or {}
    print(f"provider {info['address']} serving {info['task_classes']} as {info['roles']}", file=sys.stderr)
    watch_in_thread(node, float(config.get("watch_interval_seconds", 15)))
    uvicorn.run(
        create_provider_app(node), host=str(listen.get("host", "127.0.0.1")), port=int(listen.get("port", 8101)),
        log_level="warning",
    )  # fmt: skip
    return 0


def run() -> None:
    """The `vw-provider` command."""
    raise SystemExit(main(sys.argv[1:]))


if __name__ == "__main__":
    run()
