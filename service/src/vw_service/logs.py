"""JSON log lines. Callers pass ids, counts and lengths only: never prompt or answer text, never keys."""

from __future__ import annotations

import json
import logging
import time


def log(logger: logging.Logger, event: str, **fields: str | float | bool | None) -> None:
    logger.info(json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, separators=(",", ":")))


def configure() -> None:
    """Idempotent: one stderr handler that prints the JSON line as is."""
    logger = logging.getLogger("vw_service")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
