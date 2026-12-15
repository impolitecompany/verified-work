"""The MPP service directory: a cached copy of the public listing, a refresh, and unpaid price quotes.

    python -m vw_client.mpp_directory list                       # model services in the cached listing
    python -m vw_client.mpp_directory refresh [--out FILE]       # GET the public listing again
    python -m vw_client.mpp_directory quote SERVICE MODEL        # one unpaid request: read the 402 challenge
    python -m vw_client.mpp_directory table                      # the pricing comparison, every number labelled

Nothing here can pay: there is no key, no payment method and no credential in this module. A quote is
an ordinary POST without a credential; the service answers 402 with the price in its challenge, and
that answer is all that is read.

Where each number comes from (the labels used by `table` and the README):
  challenge  read from the `WWW-Authenticate: Payment` header of a 402 answer (`data/mpp_quotes.json`)
  directory  read from the public listing (`data/mpp_directory.json`); model services post no per-model
             price there (their prices are "dynamic"), only an intent, a currency and sometimes a hint
  list       the upstream vendor's posted price per million tokens (OpenRouter's public model list)
  computed   arithmetic on the other three, shown with its inputs
"""

from __future__ import annotations

import base64
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

DIRECTORY_URL = "https://mpp.dev/api/services"
CHAT_PATH = re.compile(r"chat|messages|responses")

# USD per million tokens (input, output) as posted on OpenRouter's public model list on 2026-12-15.
LIST_PRICES: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.09, 0.36),
    "deepseek/deepseek-v4-flash": (0.09, 0.18),
    "google/gemma-3-27b-it": (0.08, 0.16),
    "mistralai/mistral-small-3.2-24b-instruct": (0.075, 0.20),
    "openai/gpt-6-luna": (0.10, 0.50),
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    "anthropic/claude-sonnet-5.5": (2.00, 10.00),
}

# The names used in this repository's recorded data, and the same models at OpenRouter over MPP.
MODEL_IDS: dict[str, str] = {
    "openai-gpt-oss-120b": "openai/gpt-oss-120b",
    "deepseek-v4-flash": "deepseek/deepseek-v4-flash",
    "google-gemma-3-27b-it": "google/gemma-3-27b-it",
    "mistral-small-3-2-24b-instruct": "mistralai/mistral-small-3.2-24b-instruct",
    "openai-gpt-6-luna": "openai/gpt-6-luna",
    "claude-haiku-5-5": "anthropic/claude-haiku-5.5",
    "claude-sonnet-5-5": "anthropic/claude-sonnet-5.5",
}


class DirectoryError(Exception):
    pass


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    intent: str | None
    currency: str | None
    amount: int | None  # a posted fixed price; None when the price is dynamic
    hint: str | None


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    url: str
    realm: str | None
    status: str | None
    intents: tuple[str, ...]
    assets: tuple[str, ...]
    endpoints: tuple[Endpoint, ...]

    def endpoint(self, path_part: str = "chat") -> Endpoint | None:
        return next((e for e in self.endpoints if path_part in e.path), None)


@dataclass(frozen=True)
class Quote:
    """One offer read from a 402 challenge."""

    service: str
    url: str
    model: str
    max_tokens: int | None
    intent: str
    amount: int  # base units of a 6-decimal USD token
    currencies: tuple[str, ...]
    recipient: str | None
    fee_sponsored: bool
    chain_id: int | None


def _data(name: str) -> Any:
    return json.loads(resources.files("vw_client").joinpath("data", name).read_text())


def _service(raw: Mapping[str, Any]) -> Service:
    tempo = (raw.get("methods") or {}).get("tempo") or {}
    endpoints = []
    for item in raw.get("endpoints") or []:
        payment = item.get("payment") or {}
        amount = payment.get("amount")
        fixed = int(amount) if isinstance(amount, str | int) and str(amount).isdigit() else None
        currency = (payment.get("currency") or "").lower() or None
        method, path = str(item.get("method", "POST")), str(item.get("path", ""))
        endpoints.append(Endpoint(method, path, payment.get("intent"), currency, fixed, payment.get("amountHint")))
    return Service(
        id=str(raw["id"]), name=str(raw.get("name", raw["id"])), url=str(raw["serviceUrl"]).rstrip("/"),
        realm=raw.get("realm"), status=raw.get("status"), intents=tuple(tempo.get("intents") or ()),
        assets=tuple(a.lower() for a in tempo.get("assets") or ()), endpoints=tuple(endpoints),
    )  # fmt: skip


def trim(listing: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The model services of a full listing: category `ai` with a chat, messages or responses endpoint."""
    kept = []
    for raw in listing.get("services") or []:
        if "ai" not in (raw.get("categories") or []):
            continue
        endpoints = [e for e in raw.get("endpoints") or [] if CHAT_PATH.search(str(e.get("path", "")))]
        if endpoints and str(raw.get("serviceUrl", "")).startswith("https://"):
            kept.append({**raw, "endpoints": endpoints})
    return kept


class Directory:
    """The listing. `load()` reads the copy shipped with the package, or a file a refresh wrote."""

    def __init__(self, services: Sequence[Service], fetched: str, source: str) -> None:
        self.services = {service.id: service for service in services}
        self.fetched, self.source = fetched, source

    @classmethod
    def load(cls, path: str | Path | None = None) -> Directory:
        try:
            document = json.loads(Path(path).read_text()) if path else _data("mpp_directory.json")
            services = [_service(raw) for raw in document["services"]]
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise DirectoryError(f"cannot read the directory listing: {error}") from None
        return cls(services, str(document.get("fetched", "")), str(document.get("source", DIRECTORY_URL)))

    @classmethod
    def refresh(cls, http: Any = None, *, out: str | Path | None = None, today: str = "") -> Directory:
        """One GET of the public listing. Writes the trimmed copy to `out` when given."""
        import httpx

        client = http or httpx.Client(timeout=30.0, follow_redirects=True)
        try:
            response = client.get(DIRECTORY_URL, headers={"Accept": "application/json"})
            listing = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as error:
            raise DirectoryError(f"cannot fetch the directory listing: {type(error).__name__}") from None
        if not isinstance(listing, dict) or not isinstance(listing.get("services"), list):
            raise DirectoryError("the directory listing has an unexpected shape")
        kept = trim(listing)
        document = {"source": DIRECTORY_URL, "fetched": today, "version": listing.get("version"), "services": kept}
        if out:
            Path(out).write_text(json.dumps(document, indent=1, sort_keys=True))
        return cls([_service(raw) for raw in kept], today, DIRECTORY_URL)

    def get(self, service_id: str) -> Service:
        if service_id not in self.services:
            raise DirectoryError(f"no service {service_id!r} in the listing")
        return self.services[service_id]


def recorded_quotes() -> list[Quote]:
    """The quotes read from 402 challenges on the date in `data/mpp_quotes.json`."""
    quotes = []
    for q in _data("mpp_quotes.json")["quotes"]:
        currencies, sponsored = tuple(q["currencies"]), bool(q.get("fee_sponsored"))
        head = (q["service"], q["url"], q["model"], q["max_tokens"], q["intent"], int(q["amount"]))
        quotes.append(Quote(*head, currencies, q.get("recipient"), sponsored, q.get("chain_id")))
    return quotes


def quoted_amount(service: str, model: str, max_tokens: int, intent: str = "charge") -> int | None:
    """The largest recorded quote for that request, in base units; None when none was recorded."""
    amounts = [
        q.amount
        for q in recorded_quotes()
        if (q.service, q.model, q.max_tokens, q.intent) == (service, model, max_tokens, intent)
    ]
    return max(amounts) if amounts else None


def parse_challenges(headers: Sequence[str]) -> list[dict[str, Any]]:
    """The offers in `WWW-Authenticate: Payment ...` header values, with `request` decoded."""
    offers = []
    for value in headers:
        for part in re.split(r"(?:^|,\s*)Payment\s+", value.strip()):
            fields: dict[str, Any] = dict(re.findall(r'(\w+)="([^"]*)"', part))
            if "request" not in fields:
                continue
            try:
                raw = fields["request"]
                fields["request"] = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            except ValueError:
                continue
            offers.append(fields)
    return offers


def quote(url: str, body: Mapping[str, Any], http: Any = None) -> list[dict[str, Any]]:
    """One unpaid POST. Returns the offers of the 402 answer; an empty list for any other answer.

    The request carries no credential and this function has none to add, so it cannot pay.
    """
    import httpx

    client = http or httpx.Client(timeout=40.0, follow_redirects=False)
    try:
        response = client.post(url, json=dict(body))
    except httpx.HTTPError as error:
        raise DirectoryError(f"cannot reach the service: {type(error).__name__}") from None
    if response.status_code != 402:
        return []
    return parse_challenges(response.headers.get_list("www-authenticate"))


def list_price_usd(model: str, tokens_in: int, tokens_out: int) -> float | None:
    """computed: tokens times the vendor's list price."""
    if model not in LIST_PRICES:
        return None
    price_in, price_out = LIST_PRICES[model]
    return (tokens_in * price_in + tokens_out * price_out) / 1_000_000


def table(prompt_tokens: int = 60) -> str:
    """The pricing comparison as markdown. Every number names its source."""
    lines = [
        (
            "| Model | Service | Intent | max_tokens | Quote, USD (challenge) | Worst case at list price, USD (computed) "
            "| Quote / list (computed) |"
        ),
        "|---|---|---|---:|---:|---:|---:|",
    ]
    seen = set()
    for q in recorded_quotes():
        key = (q.service, q.model, q.max_tokens, q.intent)
        if q.max_tokens is None or key in seen:
            continue
        seen.add(key)
        listed = list_price_usd(q.model, prompt_tokens, q.max_tokens)
        usd = q.amount / 1_000_000
        ratio = f"{usd / listed:.2f}" if listed else "n/a"
        listed_text = f"{listed:.6f}" if listed else "n/a"
        lines.append(f"| {q.model} | {q.service} | {q.intent} | {q.max_tokens} | {usd:.6f} | {listed_text} | {ratio} |")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "refresh", "quote", "table"):
        print(__doc__)
        return 2
    try:
        if argv[0] == "list":
            directory = Directory.load()
            print(f"source {directory.source}, fetched {directory.fetched}")
            for service in directory.services.values():
                endpoint = service.endpoint("chat") or service.endpoints[0]
                price = "dynamic" if endpoint.amount is None else str(endpoint.amount)
                print(f"{service.id}\t{service.url}{endpoint.path}\t{','.join(service.intents)}\t{price}")
        elif argv[0] == "refresh":
            out = argv[argv.index("--out") + 1] if "--out" in argv else None
            import datetime

            directory = Directory.refresh(out=out, today=datetime.datetime.now(datetime.UTC).date().isoformat())
            print(f"{len(directory.services)} model services" + (f", written to {out}" if out else ""))
        elif argv[0] == "quote":
            service = Directory.load().get(argv[1])
            endpoint = service.endpoint("chat") or service.endpoints[0]
            body = {"model": argv[2], "max_tokens": 1024, "messages": [{"role": "user", "content": "What is 17 * 23?"}]}
            for offer in quote(service.url + endpoint.path, body):
                request = offer["request"]
                print(offer.get("intent"), request.get("amount"), request.get("currency"), request.get("recipient"))
        else:
            print(table())
    except (DirectoryError, IndexError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
