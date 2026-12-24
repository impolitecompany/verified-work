"""What was checked about an answer, apart from who agreed on it.

A job's settlement says which signed answers matched and who is paid. It does not say the answer is right:
several honest models can make the same mistake. This module adds a list of findings beside it. A finding names
one property, the rule and its version, where the rule came from, and `passed`, `failed` or `unknown`.

Findings are a record only. They change no answer, charge, payment or provider statistic. `correctness` is
always listed and is `unknown`, because no rule here can establish it: a passed rule covers its own property
and nothing else.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from vw_client.canonical import answer_hash, keccak256
from vw_client.settlement import to_hex

VERSION = 1
_NUMBER = re.compile(r"-?[0-9]{1,30}(\.[0-9]{1,30})?")


@dataclass(frozen=True)
class Checks:
    """The rules a buyer states with a job. Plain comparisons only: no patterns or code from a request is run."""

    one_of: tuple[str, ...] = ()
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    whole: bool = False

    @property
    def number(self) -> bool:
        return self.minimum is not None or self.maximum is not None or self.whole


def _finding(prop: str, result: str, rule: str | None, terms: Any = None) -> dict[str, Any]:
    return {
        "property": prop, "result": result, "rule": rule, "version": VERSION if rule else None,
        "source": "buyer" if rule else None,
        # The terms themselves may be private and some receipts are readable by id: only their hash is kept.
        "rule_hash": to_hex(keccak256(json.dumps(terms, separators=(",", ":")).encode())) if rule else None,
    }  # fmt: skip


def _allowed(answer: str | None, checks: Checks) -> bool:
    # The same equality that settlement uses between two answers.
    return answer is not None and answer_hash(answer) in {answer_hash(option) for option in checks.one_of}


def _number(answer: str, checks: Checks) -> bool:
    if not _NUMBER.fullmatch(answer):
        return False
    value = Decimal(answer)
    return (
        (checks.minimum is None or value >= checks.minimum)
        and (checks.maximum is None or value <= checks.maximum)
        and (not checks.whole or value == value.to_integral_value())
    )


def findings(answer: str | None, checks: Checks | None) -> list[dict[str, Any]]:
    """The evidence for a job's final answer; without an answer every rule is `unknown`."""

    def result(passed: bool) -> str:
        return "unknown" if answer is None else "passed" if passed else "failed"

    out = []
    if checks is not None and checks.one_of:
        out.append(_finding("allowed_answer", result(_allowed(answer, checks)), "one_of", list(checks.one_of)))
    if checks is not None and checks.number:
        terms = {
            "min": None if checks.minimum is None else str(checks.minimum),
            "max": None if checks.maximum is None else str(checks.maximum), "whole": checks.whole,
        }  # fmt: skip
        out.append(_finding("number_in_range", result(_number(answer or "", checks)), "number", terms))
    return [*out, _finding("correctness", "unknown", None)]
