"""Write the provider runner's config from a short lineup of wrapped providers.

    python -m vw_client.provider_lineup lineup.json [--out providers.json] [--directory FILE]

The lineup has the settings every provider shares and one short entry per provider:

    {
      "common": {
        "allow_mainnet": false, "chain_id": 42431, "settlement": "0x...", "token": "0x...", "fee_bps": 200,
        "task_classes": ["arith"], "rpc_url_env": "VW_PROVIDER_RPC_URL", "relayer": "http://127.0.0.1:8000",
        "payer_key_env": "VW_PAYER_KEY", "upstream_chain_id": 4217, "currencies": ["0x..."],
        "limits": {"daily_cap": 2000000, "per_call_max": 20000, "session_deposit_cap": 1000000},
        "bid": {"margin_bps": 2000}, "limits_per_caller": {...}
      },
      "runner": {"health": {"port": 9100}, "state_dir": "/data/providers"},
      "providers": [
        {"name": "a", "service": "openrouter", "model": "openai/gpt-oss-120b", "family": "openai",
         "roles": ["low_cost"], "intent": "session", "max_tokens": 1024, "port": 9101,
         "kms_key": "alias/example-provider-a"}
      ]
    }

An entry with `"chat": true` also serves chat turns on the terms of `common.chat` (`{"tools": true, "max_tokens":
4096, "margin_bps": 2000}`); an entry may give its own terms instead. Chat needs a service of the openai shape.

`service` is a directory id or the service's URL. For a service the directory does not list, give the chat
endpoint as `url` and any name as `service`; its quote is then read at start. An entry may override `currencies`, `limits`, `shape`
and `access_token_env`, and may name `key_env` instead of `kms_key` for a local key. `operator` is the name the market's list shows: who runs the model. Each provider gets
`listen` and `public_endpoint` on 127.0.0.1 at its port and `access_token_env` VW_PROVIDER_TOKEN_<NAME>.

Checked against the cached MPP directory (`mpp_directory.py`): the service exists, lists the intent and
an endpoint of the shape, and each currency is among its assets. Checked against the recorded 402
quotes: a quote for that model and intent offers one of the currencies, and the quote for that
`max_tokens` is within `per_call_max`. A missing quote is a warning, not an error. Then the result is
checked as a runner config (`provider_runner.load_runner`). The variables to set are printed on stderr.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .mpp_directory import Directory, DirectoryError, Service, quoted_amount, recorded_quotes
from .provider_cli import ConfigError
from .provider_protocol import ROLES
from .provider_runner import load_runner

PASSED_THROUGH = ("allow_mainnet", "chain_id", "settlement", "token", "fee_bps", "task_classes", "rpc_url_env",
                  "relayer", "bid", "limits_per_caller", "watch_interval_seconds", "watch_margin_seconds")  # fmt: skip
UPSTREAM_ONLY = ("payer_key_env", "upstream_chain_id", "currencies", "limits", "root_account", "request_extra", "chat")


def resolve_service(directory: Directory, given: str) -> Service:
    if given in directory.services:
        return directory.services[given]
    for service in directory.services.values():
        if given.rstrip("/") == service.url or given.startswith(service.url + "/"):
            return service
    raise ConfigError(f"no MPP directory service with id or URL {given!r}")


def token_env(name: str) -> str:
    return "VW_PROVIDER_TOKEN_" + name.upper().replace("-", "_")


def provider_config(common: Mapping[str, Any], entry: Mapping[str, Any], directory: Directory, warn: Any) -> dict[str, Any]:
    name = str(entry.get("name", ""))

    def need(source: Mapping[str, Any], key: str) -> Any:
        if source.get(key) in (None, "", []):
            raise ConfigError(f"{name or 'a provider'}: {key!r} is required")
        return source[key]

    url = str(entry.get("url") or "")  # the chat endpoint of a service the directory does not list
    service = None if url else resolve_service(directory, str(need(entry, "service")))
    service_id = service.id if service else str(need(entry, "service"))
    if url and service_id in directory.services:
        raise ConfigError(f"{name}: {service_id} is in the directory; leave out the url")
    model, intent = str(need(entry, "model")), str(entry.get("intent", "charge"))
    max_tokens, shape = int(need(entry, "max_tokens")), str(entry.get("shape", "openai"))
    roles = need(entry, "roles")
    if not isinstance(roles, list) or not set(roles) <= set(ROLES):
        raise ConfigError(f"{name}: roles must be a list drawn from {ROLES}")
    if service and intent not in service.intents:
        raise ConfigError(f"{name}: {service.id} does not list the {intent} intent (it lists {service.intents})")
    if service and service.endpoint("messages" if shape == "anthropic" else "chat") is None:
        raise ConfigError(f"{name}: {service.id} lists no endpoint of the {shape} shape")
    currencies = [str(c).lower() for c in entry.get("currencies") or need(common, "currencies")]
    for currency in currencies:
        if service and service.assets and currency not in service.assets:
            raise ConfigError(f"{name}: {service.id} does not list {currency} among its assets")
    limits = dict(entry.get("limits") or need(common, "limits"))
    offered = [q for q in recorded_quotes() if (q.service, q.model, q.intent) == (service_id, model, intent)]
    if offered and not any(c in {x.lower() for x in q.currencies} for q in offered for c in currencies):
        raise ConfigError(f"{name}: the recorded {intent} quotes for {model} offer none of {currencies}")
    quoted = quoted_amount(service_id, model, max_tokens, intent)
    if quoted is None:
        warn(
            f"warning: {name}: no recorded quote for {service_id} {model} {intent} at {max_tokens} tokens; "
            "the provider reads the live 402 quote at start (quote_at_start)"
        )
    elif quoted > int(limits.get("per_call_max", 0)):
        raise ConfigError(f"{name}: the recorded quote {quoted} is over per_call_max {limits.get('per_call_max')}")
    if bool(entry.get("kms_key")) == bool(entry.get("key_env")):
        raise ConfigError(f"{name}: name exactly one of kms_key and key_env")
    port = need(entry, "port")
    config: dict[str, Any] = {key: common[key] for key in PASSED_THROUGH if key in common}
    config |= {"kms_key": entry["kms_key"]} if entry.get("kms_key") else {"key_env": entry["key_env"]}
    config |= {
        "roles": roles, "family": str(need(entry, "family")),
        "listen": {"host": "127.0.0.1", "port": port}, "public_endpoint": f"http://127.0.0.1:{port}",
        "access_token_env": str(entry.get("access_token_env") or token_env(name)),
        "access": {
            "kind": "mpp", "service": service_id, "model": model, "intent": intent, "max_tokens": max_tokens,
            "shape": shape, "currencies": currencies, "limits": limits,
            "payer_key_env": str(need(common, "payer_key_env")), "chain_id": int(common.get("upstream_chain_id", 4217)),
        },
    }  # fmt: skip
    if entry.get("operator"):  # who runs the model, for the market's list
        config["name"] = str(entry["operator"])
    if quoted is None:
        # Without a recorded quote the bid would start from per_call_max; read the upstream's 402 at start.
        config["access"]["quote_at_start"] = True
    if common.get("root_account"):
        config["access"]["root_account"] = common["root_account"]
    # Extra request fields: a per-service default in `common.request_extra` ({"openrouter": {...}}), and
    # the entry's own, which wins field by field.
    extra = dict((common.get("request_extra") or {}).get(service_id) or {}) | dict(entry.get("request_extra") or {})
    if extra:
        config["access"]["request_extra"] = extra
    if url:
        config["access"]["url"] = url
    config["access"] |= {key: entry[key] for key in ("token_field", "nonce_header") if entry.get(key)}
    # Chat turns (`chat.py`): an entry's own `chat` terms, or the common ones for an entry that says `"chat": true`.
    # Never by default: whether a model takes tools, and how much output it may be asked for, is per model.
    chat = entry.get("chat")
    if chat is True:
        chat = need(common, "chat")
    if chat:
        if shape != "openai":
            raise ConfigError(f"{name}: chat turns need a service of the openai shape")
        if service and "charge" not in service.intents:
            raise ConfigError(f"{name}: chat turns are paid by charge, which {service.id} does not list")
        if not int(limits.get("chat_daily_cap", 0)) > 0:
            raise ConfigError(f"{name}: chat turns need limits.chat_daily_cap, the most they may spend in a day")
        config["chat"] = dict(chat)
    if "bare_answer" in entry:  # this model may leave the ANSWER: marker out
        config["access"]["bare_answer"] = entry["bare_answer"]
    return config


def generate(lineup: Mapping[str, Any], directory: Directory, warn: Any = print) -> dict[str, Any]:
    """The runner config for `lineup`, checked. Raises ConfigError."""
    common = lineup.get("common")
    entries = lineup.get("providers")
    if not isinstance(common, dict) or not isinstance(entries, list) or not entries:
        raise ConfigError("the lineup needs a 'common' object and a non-empty 'providers' list")
    unknown = set(common) - set(PASSED_THROUGH) - set(UPSTREAM_ONLY)
    if unknown:
        raise ConfigError(f"unknown common settings: {', '.join(sorted(unknown))}")
    runner = dict(lineup.get("runner") or {})
    runner["providers"] = [
        {"name": entry.get("name"), "config": provider_config(common, entry, directory, warn)} for entry in entries
    ]
    load_runner(runner)
    return runner


def variables(runner: Mapping[str, Any]) -> list[str]:
    """The environment variables the generated providers read, as NAME (what)."""
    names: dict[str, str] = {}
    for entry in runner["providers"]:
        config = entry["config"]
        names[config["access_token_env"]] = f"access token of {entry['name']}, 32 or more characters"
        if config.get("key_env"):
            names[config["key_env"]] = f"signing key of {entry['name']}"
        names.setdefault(config["access"]["payer_key_env"], "the upstream MPP payer key")
        if config.get("rpc_url_env"):
            names.setdefault(config["rpc_url_env"], "JSON-RPC URL for reads")
    return [f"{name} ({what})" for name, what in names.items()]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_client.provider_lineup", description="Write the provider runner config.")
    parser.add_argument("lineup", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--directory", help="a directory listing written by `mpp_directory refresh`")
    args = parser.parse_args(argv)
    try:
        directory = Directory.load(args.directory)
        runner = generate(json.loads(args.lineup.read_text()), directory, lambda text: print(text, file=sys.stderr))
        text = json.dumps(runner, indent=1) + "\n"
        if args.out:
            args.out.write_text(text)
        else:
            sys.stdout.write(text)
    except (OSError, ValueError, ConfigError, DirectoryError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print("set these variables in the runner's environment (secrets from a secret store):", file=sys.stderr)
    for line in variables(runner):
        print(f"  {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
