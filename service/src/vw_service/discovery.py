"""`GET /openapi.json` as the MPP directory reads it: OpenAPI 3.1 with `x-service-info` at the root and
`x-payment-info.offers[]` on each paid operation (github.com/tempoxyz/mpp, "Discovery").

The document is advisory: the 402 challenge of a request is what states its price. `pympp` ships the
validator the directory's rules are written against (`mpp.discovery.validate`); the tests run it on this
document.

MPPscan reads the same file with its own fields (mppscan.com/discovery/spec): `info.x-guidance`, a contact,
`x-payment-info.price` in USD and `.protocols`, and an auth mode on every operation: `security: []` when it is
open, the API key when it needs one.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

HOMEPAGE = "https://impolite.io/docs/"
LLMS = "https://github.com/impolitecompany/verified-work/blob/main/service/README.md"
CONTACT = "agentk@impolitecompany.io"
SUMMARY = "Verified answers from low-cost models, paid per answer with MPP on Tempo."
GUIDANCE = """Impolite sells verified answers. POST /v1/answers with {"prompt": "..."}. Two low-cost models from \
different vendors answer; if they disagree, a stronger model decides. End the prompt with the exact form the answer \
must take (one label, one number, one code), because answers are compared as text. Best for short, checkable work: \
classification, extraction, matching, routing. Not for open-ended writing.

To pay, send the request with no Authorization header. The 402 carries an MPP challenge (tempo, charge); pay it and \
send the same request again. The amount is an escrow, the most the job can cost. You keep the answer, the service \
keeps what the job cost (the winning provider bids, the protocol fees and any settlement gas), and the rest is \
refunded to the paying address. Impolite operates the current providers and may earn a margin on their bids. If no answer is delivered, the payment is \
refunded. A refund is sent less its own network fee.

A 202 means the job is still running: GET its poll_url until it is 200. GET /v1/payments/{payment_id} shows the \
cost and the refund. GET /v1/info lists the task classes and limits, and is free."""
CACHE_SECONDS = 60  # prices in the document follow the providers' quotes, so it is rebuilt at most this often
INCOMPLETE_SECONDS = 5

PaymentInfo = Callable[[], dict[str, Any] | None]

PAYMENT_SCHEMA = {
    "type": "object",
    "description": "Present when the request was paid with an MPP credential.",
    "properties": {
        "payment_id": {"type": "string"},
        "status": {"type": "string", "enum": ["running", "delivered", "refund_owed", "refunded"]},
        "amount": {"type": "string", "description": "base units paid: for an answer, the escrow (the most it can cost)"},
        "currency": {"type": "string"},
        "reference": {"type": "string", "description": "hash of the payer's transfer"},
        "cost": {
            "type": ["object", "null"],
            "description": "what the purchase cost: the contract's charge (the bids of the providers it paid and "
            "the fees), any settlement gas the flat fee does not cover, and the refund transfer's gas",
        },
        "kept": {"type": ["string", "null"], "description": "base units the service keeps of the payment"},
        "refund": {
            "type": ["object", "null"],
            "description": "the rest of the payment: status owed, sending, sent or kept (too small to send), the "
            "amount, and `reference`, the hash of the refund transfer once it is sent",
        },
        "status_url": {"type": "string"},
    },
}
RESPONSES: dict[str, tuple[str, dict[str, Any]]] = {
    "/v1/answers": (
        "200",
        {
            "type": "object",
            "required": ["answer", "status", "receipt_id"],
            "properties": {
                "answer": {"type": ["string", "null"], "description": "null when the job ended with no answer"},
                "status": {"type": "string", "enum": ["agreed", "resolved", "no_answer"]},
                "decided_by": {"type": "string", "enum": ["low_cost", "mid", "trusted", "nobody"]},
                "task_class": {"type": "string"},
                "receipt_id": {"type": "string"},
                "evidence": {
                    "type": "array", "description": "what was checked about the answer, apart from who agreed on it",
                    "items": {
                        "type": "object",
                        "properties": {
                            "property": {"type": "string"},
                            "result": {"type": "string", "enum": ["passed", "failed", "unknown"]},
                        },
                    },
                },
                "charged": {"type": "integer", "description": "what the settlement contract charged for the job"},
                "payment": PAYMENT_SCHEMA,
            },
        },
    ),
    "/v1/benchmarks": (
        "202",
        {
            "type": "object",
            "required": ["id", "status", "status_url"],
            "properties": {
                "id": {"type": "string"},
                "status": {"type": "string"},
                "status_url": {"type": "string"},
                "paid": {"type": "boolean"},
                "access_token": {
                    "type": "string",
                    "description": "only for a purchase paid with an MPP credential: send it as 'Authorization: "
                    "Bearer' to GET or DELETE status_url. It opens this benchmark and nothing else.",
                },
                "payment": PAYMENT_SCHEMA,
            },
        },
    ),
}


def usd_price(low: int, high: int, decimals: int) -> dict[str, str]:
    """MPPscan's `price`, from amounts in base units of a USD token: what a 402 asks for."""
    least, most = (f"{units / 10**decimals:.{decimals}f}" for units in (low, high))
    if low == high:
        return {"mode": "fixed", "currency": "USD", "amount": least}
    return {"mode": "dynamic", "currency": "USD", "min": least, "max": most}


def _calls(dependant: Any) -> set[Any]:
    return {dependant.call}.union(*(_calls(inner) for inner in dependant.dependencies))


def install_discovery(
    app: FastAPI, paid: dict[str, PaymentInfo], categories: list[str], keyed: Collection[Callable[..., Any]] = ()
) -> None:
    """`paid` maps the path of a paid POST operation to a function returning its `x-payment-info`, or None
    while that operation is not for sale. A route that depends on a function in `keyed` needs an API key."""
    lock = threading.Lock()
    cache: dict[str, Any] = {"at": 0.0, "schema": None}

    def build() -> dict[str, Any]:
        schema = get_openapi(title=app.title, version=app.version, openapi_version="3.1.0", routes=app.routes)
        schema["x-service-info"] = {
            "categories": categories,
            "docs": {"homepage": HOMEPAGE, "apiReference": "/openapi.json", "llms": LLMS},
        }
        schema["info"] |= {"description": SUMMARY, "x-guidance": GUIDANCE, "contact": {"email": CONTACT}}
        schema.setdefault("components", {})["securitySchemes"] = {"apiKey": {"type": "http", "scheme": "bearer"}}
        for route in app.routes:
            if isinstance(route, APIRoute) and route.include_in_schema:
                security: list[dict[str, list[str]]] = [{"apiKey": []}] if _calls(route.dependant) & set(keyed) else []
                for method in route.methods or ():
                    schema["paths"][route.path_format][method.lower()]["security"] = security
        for path, payment_info in paid.items():
            operation = schema.get("paths", {}).get(path, {}).get("post")
            info = payment_info() if operation is not None else None
            if operation is None or info is None:
                continue
            operation["x-payment-info"] = info
            del operation["security"]  # paid, or an API key: the payment is the auth mode a directory lists
            responses = operation.setdefault("responses", {})
            responses["402"] = {
                "description": "Payment Required. The WWW-Authenticate: Payment challenge states the price of "
                "this request; pay it and send the same request again with Authorization: Payment."
            }
            status, body_schema = RESPONSES[path]
            ok = responses.setdefault(status, {"description": "Successful response"})
            ok["content"] = {"application/json": {"schema": body_schema}}
        return schema

    def openapi() -> dict[str, Any]:
        with lock:
            now = time.monotonic()
            if cache["schema"] is None or now - cache["at"] >= CACHE_SECONDS:
                built = build()
                # Just after a start the providers have no quotes yet: a document without a price is kept briefly.
                infos = [built["paths"].get(path, {}).get("post", {}).get("x-payment-info") for path in paid]
                complete = all("price" in info for info in infos if info and info.get("dynamic"))
                done = time.monotonic()  # after the build, so that a slow one does not expire at once
                cache["schema"], cache["at"] = built, done if complete else done - CACHE_SECONDS + INCOMPLETE_SECONDS
            schema: dict[str, Any] = cache["schema"]
            return schema

    app.openapi = openapi  # type: ignore[method-assign]
    # The directory asks for the document to be served with caching; FastAPI's own route sets no header.
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != "/openapi.json"]

    @app.get("/openapi.json", include_in_schema=False, response_model=None)
    def openapi_document() -> JSONResponse:
        return JSONResponse(app.openapi(), headers={"Cache-Control": f"public, max-age={CACHE_SECONDS}"})
