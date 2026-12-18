"""`GET /openapi.json` as the MPP directory reads it: OpenAPI 3.1 with `x-service-info` at the root and
`x-payment-info.offers[]` on each paid operation (github.com/tempoxyz/mpp, "Discovery").

The document is advisory: the 402 challenge of a request is what states its price. `pympp` ships the
validator the directory's rules are written against (`mpp.discovery.validate`); the tests run it on this
document.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

HOMEPAGE = "https://impolite.io/docs/"
LLMS = "https://github.com/impolitecompany/verified-work/blob/main/service/README.md"
CACHE_SECONDS = 60  # prices in the document follow the providers' quotes, so it is rebuilt at most this often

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


def install_discovery(app: FastAPI, paid: dict[str, PaymentInfo], categories: list[str]) -> None:
    """`paid` maps the path of a paid POST operation to a function returning its `x-payment-info`, or None
    while that operation is not for sale."""
    lock = threading.Lock()
    cache: dict[str, Any] = {"at": 0.0, "schema": None}

    def build() -> dict[str, Any]:
        schema = get_openapi(title=app.title, version=app.version, openapi_version="3.1.0", routes=app.routes)
        schema["x-service-info"] = {
            "categories": categories,
            "docs": {"homepage": HOMEPAGE, "apiReference": "/openapi.json", "llms": LLMS},
        }
        for path, payment_info in paid.items():
            operation = schema.get("paths", {}).get(path, {}).get("post")
            info = payment_info() if operation is not None else None
            if operation is None or info is None:
                continue
            operation["x-payment-info"] = info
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
                cache["schema"], cache["at"] = build(), now
            schema: dict[str, Any] = cache["schema"]
            return schema

    app.openapi = openapi  # type: ignore[method-assign]
    # The directory asks for the document to be served with caching; FastAPI's own route sets no header.
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != "/openapi.json"]

    @app.get("/openapi.json", include_in_schema=False, response_model=None)
    def openapi_document() -> JSONResponse:
        return JSONResponse(app.openapi(), headers={"Cache-Control": f"public, max-age={CACHE_SECONDS}"})
