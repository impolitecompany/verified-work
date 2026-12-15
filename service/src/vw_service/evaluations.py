"""Evaluations: run a caller's own {prompt, expected} items and compare against single models."""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import Any

from vw_client.canonical import canonical

from .config import nano_to_usd
from .errors import ApiError
from .logs import log
from .pipeline import Pipeline, prompt_digest

logger = logging.getLogger("vw_service")


@dataclass(frozen=True)
class EvalItem:
    prompt: str
    expected: str


def new_evaluation_id() -> str:
    return "eval_" + secrets.token_urlsafe(16)


def _same(answer: str | None, expected: str) -> bool:
    """SPEC comparison: exact equality of canonical answers. No answer is a wrong answer."""
    return answer is not None and canonical(answer) == canonical(expected) != b""


def _skipped(index: int, item: EvalItem, reason: str) -> dict[str, Any]:
    return {
        "index": index,
        "prompt_sha256": prompt_digest(item.prompt),
        "prompt_chars": len(item.prompt),
        "status": "skipped",
        "skip_reason": reason,
    }


def run_item(
    pipeline: Pipeline, index: int, item: EvalItem, *, task_class: str, key_id: int | None, evaluation_id: str
) -> tuple[dict[str, Any], dict[str, int]]:
    """One item under the pipeline lock. Returns (row, nano/micro totals for the summary)."""
    with pipeline.lock:
        trial = key_id is None
        if trial and not pipeline.trial_budget_left():
            return _skipped(index, item, "trial_budget_exhausted"), {}
        try:
            calls = pipeline.begin(item.prompt)
            if key_id is not None:
                pipeline.check_funds(key_id, pipeline.budget_for(None))
        except ApiError as error:
            return _skipped(index, item, error.code), {}
        providers = calls.providers
        # The two single-model baselines first; the pipeline reuses these calls where it needs the same model.
        trusted = calls.get(providers.trusted_model)
        low_cost = calls.get(pipeline.baseline_model)
        try:
            if calls.fatal is not None:
                raise ApiError(503, "upstream_budget_exhausted", "model spend cap reached")
            report = pipeline.run(
                calls, task_class=task_class, max_price=None, key_id=key_id, evaluation_id=evaluation_id
            )
        except ApiError as error:
            return _skipped(index, item, error.code), {}
        finally:
            if trial:
                pipeline.book_trial_spend(calls)

    trusted_answer = canonical(trusted.text).decode("utf-8") or None
    low_cost_answer = canonical(low_cost.text).decode("utf-8") or None
    row = {
        "index": index,
        "prompt_sha256": prompt_digest(item.prompt),
        "prompt_chars": len(item.prompt),
        "expected": canonical(item.expected).decode("utf-8"),
        "status": report.status,
        "receipt_id": report.receipt_id,
        "pipeline": {
            "answer": report.answer,
            "correct": _same(report.answer, item.expected),
            "providers": [line.name for line in report.providers],
            "charged": report.charged,
            "model_cost_usd": nano_to_usd(report.model_cost_nano),
        },
        "trusted_alone": {
            "answer": trusted_answer,
            "correct": _same(trusted_answer, item.expected),
            "model_cost_usd": nano_to_usd(trusted.cost_nano),
        },
        "low_cost_alone": {
            "answer": low_cost_answer,
            "correct": _same(low_cost_answer, item.expected),
            "model_cost_usd": nano_to_usd(low_cost.cost_nano),
        },
    }
    totals = {
        "pipeline_nano": report.model_cost_nano,
        "trusted_nano": trusted.cost_nano,
        "low_cost_nano": low_cost.cost_nano,
        "charged": report.charged,
        "fee": report.fee,
    }
    return row, totals


def summarise(pipeline: Pipeline, rows: list[dict[str, Any]], totals: list[dict[str, int]]) -> dict[str, Any]:
    done = [row for row in rows if row["status"] != "skipped"]
    count = len(done)

    def side(name: str, nano_key: str) -> dict[str, Any]:
        correct = sum(bool(row[name]["correct"]) for row in done)
        return {
            "correct": correct,
            "accuracy": correct / count if count else None,
            "model_cost_usd": nano_to_usd(sum(t.get(nano_key, 0) for t in totals)),
        }

    assert pipeline.providers is not None
    return {
        "items": len(rows),
        "evaluated": count,
        "skipped": len(rows) - count,
        "pipeline": side("pipeline", "pipeline_nano")
        | {
            "charged": sum(t.get("charged", 0) for t in totals),
            "fee": sum(t.get("fee", 0) for t in totals),
            **{status: sum(row["status"] == status for row in done) for status in ("agreed", "resolved", "no_answer")},
        },
        "trusted_alone": {"model": pipeline.providers.trusted_model} | side("trusted_alone", "trusted_nano"),
        "low_cost_alone": {"model": pipeline.baseline_model} | side("low_cost_alone", "low_cost_nano"),
    }


def run_evaluation(
    pipeline: Pipeline, evaluation_id: str, items: list[EvalItem], *, task_class: str, key_id: int | None
) -> None:
    """The background job. Items are held in memory only; rows store a hash and a length, not the prompt."""
    store = pipeline.store
    rows: list[dict[str, Any]] = []
    totals: list[dict[str, int]] = []
    try:
        store.update_evaluation(evaluation_id, status="running", items_done=0)
        for index, item in enumerate(items):
            row, total = run_item(
                pipeline, index, item, task_class=task_class, key_id=key_id, evaluation_id=evaluation_id
            )
            rows.append(row)
            totals.append(total)
            store.update_evaluation(evaluation_id, status="running", items_done=len(rows))
        result = {"summary": summarise(pipeline, rows, totals), "rows": rows}
        store.update_evaluation(evaluation_id, status="done", items_done=len(rows), result=result)
        log(logger, "evaluation_done", evaluation_id=evaluation_id, items=len(rows), key_id=key_id)
    except Exception as error:  # noqa: BLE001 - a background job must always leave a final status
        store.update_evaluation(evaluation_id, status="failed", items_done=len(rows), error=type(error).__name__)
        log(logger, "evaluation_failed", evaluation_id=evaluation_id, error_type=type(error).__name__)
