"""The few Stripe calls card payments need, over plain HTTPS, and the check of a webhook's signature."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

import httpx

API = "https://api.stripe.com"
VERSION = "2026-12-16.endive"  # pinned, so that an account upgrade changes nothing here
SIGNATURE_SECONDS = 300
RETRY_STATUSES = (401, 403, 409, 429)  # ours to fix, or a moment's trouble: says nothing about the payment


class StripeUnclear(Exception):
    """No usable answer: the request may or may not have been carried out. Ask again with the same key."""


class StripeRefused(Exception):
    """Stripe answered that it did not do it. `card` is True when the customer's bank or card is the reason."""

    def __init__(self, code: str, card: bool) -> None:
        super().__init__(code)
        self.code, self.card = code, card


class Stripe:
    def __init__(self, secret_key: str, transport: httpx.BaseTransport | None = None) -> None:
        self._headers = {"Authorization": f"Bearer {secret_key}", "Stripe-Version": VERSION}
        self._transport = transport

    def __repr__(self) -> str:
        return "Stripe()"

    def _send(self, method: str, path: str, *, idempotency: str = "", **kwargs: Any) -> dict[str, Any]:
        headers = self._headers | ({"Idempotency-Key": idempotency} if idempotency else {})
        try:
            with httpx.Client(base_url=API, timeout=20.0, transport=self._transport, trust_env=False) as client:
                response = client.request(method, path, headers=headers, **kwargs)
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise StripeUnclear(type(error).__name__) from None
        if response.status_code == 200 and isinstance(body, dict):
            return body
        if response.status_code >= 500 or response.status_code < 400 or response.status_code in RETRY_STATUSES:
            raise StripeUnclear(f"status {response.status_code}")
        error_part = body.get("error") if isinstance(body, dict) else None
        detail: dict[str, Any] = error_part if isinstance(error_part, dict) else {}
        code = str(detail.get("code") or detail.get("type") or response.status_code)
        raise StripeRefused(code, detail.get("type") == "card_error")

    def post(self, path: str, form: Mapping[str, str], idempotency: str) -> dict[str, Any]:
        return self._send("POST", path, idempotency=idempotency, data=dict(form))

    def get(self, path: str, query: Mapping[str, str] | None = None) -> dict[str, Any]:
        return self._send("GET", path, params=dict(query or {}))


def verified_event(payload: bytes, header: str, secret: str, now: int) -> dict[str, Any] | None:
    """The event, when Stripe signed exactly these bytes with `secret` in the last five minutes; else None."""
    stamp, signatures = "", []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            stamp = value
        elif name == "v1":
            signatures.append(value)
    if not secret or not (stamp.isascii() and stamp.isdigit()) or len(stamp) > 12:
        return None
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected.encode(), sent.encode()) for sent in signatures):
        return None
    if abs(now - int(stamp)) > SIGNATURE_SECONDS:
        return None
    try:
        event = json.loads(payload)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None
