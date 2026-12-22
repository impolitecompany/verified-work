"""The benchmark: the same reviewed examples through several ways of getting an answer, scored side by side.

A buyer who is about to switch models has examples whose correct value somebody already reviewed. This
module runs them through up to four arms and reports what would change:

    current          the buyer's current system, read from the `current` column (no call is made)
    cheap_alone      one low-cost model
    checked          two low-cost models of different vendor families; when they differ a mid model
                     decides if it matches one of them, otherwise a trusted model answers
    expensive_alone  one expensive model (optional)

It runs on the buyer's own machine against the buyer's own model endpoint, or we run it for them; the
code is the same. Nothing leaves the machine except the model calls themselves: no telemetry, no upload,
and the three reports (JSON, Markdown, one self-contained HTML page) are written to a local directory.

    python -m vw_client.benchmark run --examples examples.jsonl --task task.json --config config.json --out report/
    python -m vw_client.benchmark demo --case orders --out demo-orders/      # offline, scripted models

Input
-----
Examples: JSONL or CSV with the columns `id`, `input` (text), `label` (the reviewed correct value),
optionally `current` (what the current system answered), `severity` (critical, high, normal, low; normal
when absent) and `exclude` (a reason; the example is then left out and counted under it). At most 100
examples are run; later ones are excluded as `over_limit`.

Task (JSON): `name`, `instruction`, `field`, `answer_format` (text shown to the model), `rule`, and for the
rule `tolerance` or `catalog_file` / `catalog`; optionally `answer_pattern`, a regular expression an answer
must match in full. The rule says when two answers are the same answer:

    exact     equal after trimming surrounding whitespace
    casefold  equal ignoring case and runs of whitespace
    numeric   both are numbers (currency signs, thousands separators and accounting brackets are read);
              an answer is correct when it is within `tolerance` of the label
    catalog   the answer is one of the ids in the catalog (case and whitespace ignored); anything else
              is not an answer

An answer that is not in an allowed form counts as no answer. Two models agree when their canonical
answers are equal, exactly as in the market, where agreement is equality of answer hashes; `tolerance`
applies to scoring against the label only.

Spending ceiling
----------------
`ceiling_usd` is enforced before every call: the call's worst case at the posted prices (every byte of
the prompt counted as a token, the full `max_tokens` of output) must fit under what is left. When it
does not, the run stops, the example in progress is dropped, and the report is marked partial.

What the checked arm reuses
---------------------------
The outcome of each checked case (who decided, who would be paid, the fee) is computed by
`vw_client.settlement.expected_event`, the function that mirrors the contract's settlement rule, from the
answers' hashes and the contract terms in the configuration (`fee_bps`, `flat_fee_units`). No value of
those terms is built in.

Decision rules
--------------
See `DECISION_RULES`. The decision is made by those rules and never by a model.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol

from .canonical import keccak256
from .settlement import ZERO32, JobAuthorization, Settlement, expected_event

SCHEMA = "vw-benchmark/1"
NANO = 1_000_000_000
MAX_EXAMPLES = 100
SEVERITIES = ("critical", "high", "normal", "low")
RULES = ("exact", "casefold", "numeric", "catalog")
ARMS = ("current", "cheap_alone", "checked", "expensive_alone")
CANDIDATES = ("checked", "cheap_alone", "expensive_alone")  # order used for "by arm"
MIN_ELIGIBLE = 30
MAX_CURRENT_MISSING_SHARE = 0.10
Z95 = 1.959963984540054

DECISION_RULES = (
    "The decision compares the checked arm with the current system. Rules are applied in this order; the first that fits decides.",
    ("1. Collect more evidence when the evidence is thin: the run stopped early (spending ceiling), fewer than "
    f"{MIN_ELIGIBLE} examples were completed, the checked arm was not run, there is no `current` column, or the "
    f"current answer is missing for more than {int(MAX_CURRENT_MISSING_SHARE * 100)}% of the completed examples."),
    ("2. Collect more evidence when the checked arm made a new mistake on an example of critical severity "
    "(an example the current system had right)."),
    ("3. Keep current when the checked arm is measurably less accurate: the 95% interval of the accuracy "
    "difference lies entirely below zero."),
    "4. Test a limited switch when the checked arm is measurably more accurate: the interval lies entirely above zero.",
    ("5. Otherwise the sample cannot tell the two apart on accuracy, and cost and the direction of the changes "
    "decide. Total cost lower than current (the current cost per call must be known) and no more new mistakes "
    "than mistakes fixed: test a limited switch. Total cost lower but more new mistakes than fixed: collect "
    "more evidence. Not cheaper, or current cost unknown, and more fixed than new: collect more evidence. "
    "Not cheaper, or current cost unknown, and no more fixed than new: keep current."),
    "New mistakes and fixed mistakes are never netted against each other in the scorecard; rule 5 only compares their counts.",
)


class BenchmarkError(Exception):
    """The inputs cannot be used: a bad task, configuration or examples file."""


# ---- money ---------------------------------------------------------------------------------------


def usd_to_nano(value: Any) -> int:
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        raise BenchmarkError(f"{value!r} is not a decimal amount in USD") from None
    if not amount.is_finite() or amount < 0:
        raise BenchmarkError(f"{value!r} must be a finite non-negative amount in USD")
    return int((amount * NANO).to_integral_value(rounding=ROUND_CEILING))


def usd(nano: int | None) -> str | None:
    """Nano-dollars as a decimal string with six places (a millionth of a dollar)."""
    if nano is None:
        return None
    sign, value = ("-" if nano < 0 else ""), abs(nano)
    micro = (value + 500) // 1000
    return f"{sign}{micro // 1_000_000}.{micro % 1_000_000:06d}"


# ---- the task and its canonicalisation rule ------------------------------------------------------


def _clean(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().strip("`\"'*").strip()


def parse_number(text: str) -> Decimal | None:
    """A number as people write amounts: `$1,234.50`, `1 234.5 USD`, `(120.00)` for minus 120."""
    cleaned = _clean(text)
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    cleaned = re.sub(r"(?i)\b(usd|eur|gbp)\b|[$€£\s,_()]", "", cleaned)
    if negative and cleaned.startswith("-"):
        return None
    if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)", cleaned):
        return None
    value = Decimal(cleaned)
    return -value if negative else value


def _number_text(value: Decimal) -> str:
    return "0" if value == 0 else format(value.normalize(), "f")


@dataclass(frozen=True)
class Task:
    name: str
    instruction: str
    field: str
    answer_format: str
    rule: str
    tolerance: Decimal = Decimal(0)
    catalog: tuple[tuple[str, str], ...] = ()  # (id, description)
    answer_pattern: str | None = None
    task_class: str = "benchmark"

    def __post_init__(self) -> None:
        if self.rule not in RULES:
            raise BenchmarkError(f"rule must be one of {', '.join(RULES)}")
        if not self.instruction.strip() or not self.field.strip():
            raise BenchmarkError("the task needs an instruction and a field")
        if self.rule == "catalog" and not self.catalog:
            raise BenchmarkError("the catalog rule needs a catalog")
        if self.rule == "catalog" and len(self._ids) != len(self.catalog):
            raise BenchmarkError("two catalog ids are the same when case and whitespace are ignored")
        if self.tolerance < 0:
            raise BenchmarkError("tolerance must not be negative")
        if self.answer_pattern is not None:
            try:
                re.compile(self.answer_pattern)
            except re.error:
                raise BenchmarkError("answer_pattern is not a valid regular expression") from None

    @cached_property
    def _ids(self) -> dict[str, str]:
        return {"".join(_clean(item).split()).casefold(): item for item, _ in self.catalog}

    def canonical(self, text: str | None) -> str | None:
        """The canonical form of an answer, or None when it is empty or not in an allowed form."""
        if text is None or not text.strip():
            return None
        if self.answer_pattern is not None and not re.fullmatch(self.answer_pattern, text.strip()):
            return None
        if self.rule == "exact":
            return text.strip()
        if self.rule == "casefold":
            return " ".join(_clean(text).split()).casefold() or None
        if self.rule == "numeric":
            number = parse_number(text)
            return None if number is None else _number_text(number)
        return self._ids.get("".join(_clean(text).split()).casefold())

    def correct(self, answer: str | None, label: str) -> bool:
        """Whether a canonical answer is the (canonical) label; for numbers, within the tolerance."""
        if answer is None:
            return False
        if self.rule == "numeric":
            return abs(Decimal(answer) - Decimal(label)) <= self.tolerance
        return answer == label

    def prompt(self, text: str) -> str:
        parts = [self.instruction.strip(), f"Field to return: {self.field.strip()}"]
        if self.answer_format.strip():
            parts.append(f"Answer form: {self.answer_format.strip()}")
        if self.catalog:
            lines = "\n".join(f"- {item}: {description}" if description else f"- {item}" for item, description in self.catalog)
            parts.append("Catalog (answer with exactly one id from it):\n" + lines)
        return "\n\n".join(parts) + "\n\nInput:\n" + text.strip()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name, "instruction": self.instruction, "field": self.field,
            "answer_format": self.answer_format, "rule": self.rule,
        }  # fmt: skip
        if self.rule == "numeric":
            out["tolerance"] = str(self.tolerance)
        if self.catalog:
            out["catalog"] = [{"id": item, "description": description} for item, description in self.catalog]
        if self.answer_pattern is not None:
            out["answer_pattern"] = self.answer_pattern
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any], base: Path | None = None) -> Task:
        try:
            catalog = _catalog(data.get("catalog") or [])
            if data.get("catalog_file"):
                if base is None:
                    raise BenchmarkError("catalog_file is not accepted here; send the catalog itself")
                catalog = read_catalog(base / str(data["catalog_file"]))
            return cls(
                name=str(data.get("name") or "benchmark"), instruction=str(data["instruction"]), field=str(data["field"]),
                answer_format=str(data.get("answer_format") or ""), rule=str(data["rule"]),
                tolerance=Decimal(str(data.get("tolerance") or "0")), catalog=catalog,
                answer_pattern=None if data.get("answer_pattern") in (None, "") else str(data["answer_pattern"]),
            )  # fmt: skip
        except KeyError as missing:
            raise BenchmarkError(f"the task is missing {missing.args[0]!r}") from None
        except InvalidOperation:
            raise BenchmarkError("tolerance is not a number") from None


def _catalog(entries: Any) -> tuple[tuple[str, str], ...]:
    out = []
    for entry in entries:
        if isinstance(entry, Mapping):
            out.append((str(entry["id"]).strip(), str(entry.get("description") or "").strip()))
        else:
            out.append((str(entry).strip(), ""))
    return tuple(item for item in out if item[0])


def read_catalog(path: Path) -> tuple[tuple[str, str], ...]:
    """A catalog file: one entry per line, the id first, then optionally a tab or comma and a description."""
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            item, _, description = line.replace("\t", ",", 1).partition(",")
            entries.append({"id": item, "description": description})
    return _catalog(entries)


# ---- examples and exclusions ---------------------------------------------------------------------


@dataclass(frozen=True)
class Example:
    id: str
    input: str
    label: str  # canonical
    current: str | None  # as given; None when the column is absent or empty for this example
    severity: str = "normal"


@dataclass(frozen=True)
class Exclusion:
    id: str
    reason: str


def read_rows(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".csv":
        return [dict(row) for row in csv.DictReader(text.splitlines())]
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                raise BenchmarkError(f"line {number} of {path.name} is not JSON") from None
            if not isinstance(row, dict):
                raise BenchmarkError(f"line {number} of {path.name} is not an object")
            rows.append(row)
    return rows


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def prepare(rows: Sequence[Mapping[str, Any]], task: Task, limit: int = MAX_EXAMPLES) -> tuple[list[Example], list[Exclusion]]:
    """Splits the rows into the examples that are run and the ones left out, each with its reason."""
    examples: list[Example] = []
    excluded: list[Exclusion] = []
    seen: set[str] = set()
    for number, row in enumerate(rows, 1):
        ident = _text(row.get("id")).strip() or f"row-{number}"
        label = task.canonical(_text(row.get("label")))
        severity = _text(row.get("severity")).strip().lower() or "normal"
        marked = _text(row.get("exclude")).strip()
        if marked:
            reason = "marked: " + marked[:60]
        elif ident in seen:
            reason = "duplicate_id"
        elif not _text(row.get("input")).strip():
            reason = "empty_input"
        elif not _text(row.get("label")).strip():
            reason = "missing_label"
        elif label is None:
            reason = "label_not_in_allowed_form"
        elif severity not in SEVERITIES:
            reason = "unknown_severity"
        elif len(examples) >= limit:
            reason = "over_limit"
        else:
            reason = ""
        seen.add(ident)
        if reason:
            excluded.append(Exclusion(ident, reason))
            continue
        assert label is not None
        current = _text(row.get("current")).strip() if "current" in row else ""
        examples.append(Example(ident, _text(row.get("input")).strip(), label, current or None, severity))
    return examples, excluded


# ---- models --------------------------------------------------------------------------------------


class Access(Protocol):
    """Anything with `answer(prompt, task_class)` returning an object with `text` and `cost_nano`
    (`vw_client.provider_server.ModelAccess`: an OpenAI-compatible endpoint, an MPP upstream, a table).
    A failed call raises; an exception with a `cost_nano` attribute says what the failure cost."""

    def answer(self, prompt: str, task_class: str) -> Any: ...


@dataclass(frozen=True)
class Reply:
    text: str
    cost_nano: int


class ScriptedFailure(Exception):
    def __init__(self, cost_nano: int) -> None:
        super().__init__("no scripted answer")
        self.cost_nano = cost_nano


class ScriptedAccess:
    """Outputs from a table (prompt -> text), with a cost computed from the posted prices as if tokens
    were used: a quarter of the prompt's bytes in, `tokens_out` out. An empty or absent output is a failed call."""

    def __init__(self, outputs: Mapping[str, str], *, in_nano_per_mtok: int, out_nano_per_mtok: int, tokens_out: int = 40) -> None:
        self._outputs = dict(outputs)
        self._prices = (in_nano_per_mtok, out_nano_per_mtok)
        self._tokens_out = tokens_out
        self.calls = 0

    def answer(self, prompt: str, task_class: str) -> Reply:
        self.calls += 1
        tokens_in = len(prompt.encode("utf-8")) // 4
        cost = -(-(tokens_in * self._prices[0] + self._tokens_out * self._prices[1]) // 1_000_000)
        text = self._outputs.get(prompt, "")
        if not text:
            raise ScriptedFailure(cost)
        return Reply(text, cost)


@dataclass
class Model:
    """One model with its posted prices, which bound a call's cost before it is made."""

    name: str
    access: Access
    family: str
    in_nano_per_mtok: int = 0
    out_nano_per_mtok: int = 0
    max_tokens: int = 256
    per_call_nano: int = 0  # a flat price per call, for access that is priced that way
    overhead_tokens: int = 256  # system prompt and chat framing
    live: bool = True  # False: scripted or recorded outputs, so its spend is not a measurement

    def worst_case_nano(self, prompt: str) -> int:
        tokens_in = len(prompt.encode("utf-8")) + self.overhead_tokens  # a token is at least one byte
        metered = -(-(tokens_in * self.in_nano_per_mtok + self.max_tokens * self.out_nano_per_mtok) // 1_000_000)
        return self.per_call_nano + metered


@dataclass(frozen=True)
class Arms:
    cheap_alone: str | None = None
    low_cost: tuple[str, str] | None = None  # the checked arm's pair
    mid: str | None = None
    trusted: str | None = None
    expensive_alone: str | None = None

    @property
    def checked(self) -> bool:
        return self.low_cost is not None

    def names(self) -> list[str]:
        used = [self.cheap_alone, *(self.low_cost or ()), self.mid, self.trusted, self.expensive_alone]
        return [name for name in dict.fromkeys(used) if name is not None]


@dataclass(frozen=True)
class ContractTerms:
    """The settlement contract's terms, as read from configuration or from the contract. Nothing is assumed."""

    fee_bps: int
    flat_fee_units: int
    token_decimals: int = 6
    gas_per_job: int | None = None
    base_fee_wei: int | None = None
    source: str = ""

    @property
    def nano_per_unit(self) -> int:
        return int(10 ** (9 - self.token_decimals))

    @property
    def gas_nano_per_job(self) -> int | None:
        if self.gas_per_job is None or self.base_fee_wei is None:
            return None
        return self.gas_per_job * self.base_fee_wei // NANO  # USD = gas x base fee / 1e18

    def to_json(self) -> dict[str, Any]:
        return {
            "fee_bps": self.fee_bps, "flat_fee_units": self.flat_fee_units, "token_decimals": self.token_decimals,
            "flat_fee_usd": usd(self.flat_fee_units * self.nano_per_unit), "gas_per_job": self.gas_per_job,
            "base_fee_wei": self.base_fee_wei, "source": self.source,
        }  # fmt: skip

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ContractTerms:
        if "fee_bps" not in data or "flat_fee_units" not in data:
            raise BenchmarkError("contract terms need fee_bps and flat_fee_units (read them from the contract)")
        decimals = int(data.get("token_decimals", 6))
        if not 0 <= decimals <= 9 or int(data["fee_bps"]) < 0 or int(data["flat_fee_units"]) < 0:
            raise BenchmarkError("contract terms are out of range")
        return cls(
            int(data["fee_bps"]), int(data["flat_fee_units"]), decimals,
            None if data.get("gas_per_job") is None else int(data["gas_per_job"]),
            None if data.get("base_fee_wei") is None else int(data["base_fee_wei"]), str(data.get("source") or ""),
        )  # fmt: skip


# ---- running -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    model: str
    raw: str | None
    answer: str | None  # canonical; None: failed, empty, or not in an allowed form
    cost_nano: int
    attempts: int


@dataclass(frozen=True)
class ArmCase:
    """One arm's result on one example. `cost_nano` is the model spend of every attempt the arm made."""

    answer: str | None
    correct: bool
    cost_nano: int | None = 0  # None: unknown (the current system when no cost per call was given)
    rung: str = ""  # checked arm: low_cost, mid, trusted, nobody
    pair_agreed: bool = False
    calls: int = 0
    retries: int = 0
    fee_units: int = 0  # checked arm: the contract's fee for this job at the configured terms
    flat_fee_units: int = 0  # the part of `fee_units` that is the flat per-job fee
    charged_units: int = 0  # checked arm: what the contract would charge the caller in the market


@dataclass(frozen=True)
class CaseResult:
    example: Example
    arms: dict[str, ArmCase]


class _CeilingReached(Exception):
    pass


def _hash(answer: str | None) -> bytes:
    return ZERO32 if answer is None else keccak256(answer.encode("utf-8"))


_PARTIES = tuple(bytes([n]) * 20 for n in (0xC0, 0xA1, 0xB2, 0x3D, 0x77, 0x70))


def settle_checked(
    terms: ContractTerms, a: Call, b: Call, mid: Call | None, trusted: Call | None, has_mid: bool, markup_bps: int = 0
) -> ArmCase:
    """The checked arm's outcome for one example, decided by the contract's own rule (`expected_event`).
    Each provider's price is what its model call cost, plus `markup_bps`, in the contract's token units."""

    def price(call: Call | None) -> int:
        if call is None:
            return 0
        return -(-(call.cost_nano * (10_000 + markup_bps)) // (10_000 * terms.nano_per_unit))

    caller, pa, pb, pm, pt, token = _PARTIES
    prices = (price(a), price(b), price(mid), price(trusted))
    auth = JobAuthorization(
        caller=caller, nonce=0, token=token, provider_a=pa, provider_b=pb, mid_provider=pm if has_mid else bytes(20),
        trusted_provider=pt, task_class=ZERO32, spec_hash=ZERO32, max_price_a=prices[0], max_price_b=prices[1],
        max_price_mid=prices[2], max_price_trusted=prices[3], max_fee_bps=terms.fee_bps,
        max_flat_fee=terms.flat_fee_units, budget=0, reveal_deadline=0, expiry=0,
    )  # fmt: skip
    event = expected_event(
        Settlement(
            auth=auth, price_a=prices[0], answer_hash_a=_hash(a.answer), price_b=prices[1], answer_hash_b=_hash(b.answer),
            price_mid=prices[2], mid_hash=_hash(mid.answer if mid else None), price_trusted=prices[3],
            trusted_hash=_hash(trusted.answer if trusted else None),
        ),
        terms.fee_bps, terms.flat_fee_units,
    )  # fmt: skip
    calls = [call for call in (a, b, mid, trusted) if call is not None]
    by_hash = {_hash(call.answer): call.answer for call in calls if call.answer is not None}
    return ArmCase(
        answer=by_hash.get(event.final_hash), correct=False, cost_nano=sum(call.cost_nano for call in calls),
        rung=event.decided_by, pair_agreed=a.answer is not None and a.answer == b.answer, calls=sum(c.attempts for c in calls),
        retries=sum(c.attempts - 1 for c in calls), fee_units=event.fee, charged_units=event.charged,
        flat_fee_units=event.flat_fee,
    )  # fmt: skip


@dataclass
class Runner:
    task: Task
    models: Mapping[str, Model]
    arms: Arms
    ceiling_nano: int
    terms: ContractTerms | None = None
    current_cost_nano: int | None = None  # per call of the current system; None: unknown
    retries: int = 1  # after a failed call; an answer in a wrong form is not retried
    markup_bps: int = 0
    min_eligible: int = MIN_ELIGIBLE
    progress: Callable[[int, int], None] | None = None
    spent_nano: int = field(default=0, init=False)
    dropped_nano: int = field(default=0, init=False)
    failed: Counter[str] = field(default_factory=Counter, init=False)  # model -> attempts that gave no answer

    def __post_init__(self) -> None:
        for name in self.arms.names():
            if name not in self.models:
                raise BenchmarkError(f"arm names model {name!r}, which is not configured")
        if self.arms.checked:
            assert self.arms.low_cost is not None
            first, second = (self.models[name] for name in self.arms.low_cost)
            if self.arms.low_cost[0] == self.arms.low_cost[1] or first.family == second.family:
                raise BenchmarkError("the checked arm needs two low-cost models of different vendor families")
            if self.arms.trusted is None:
                raise BenchmarkError("the checked arm needs a trusted model")
            if self.terms is None:
                raise BenchmarkError("the checked arm needs the contract terms (fee_bps, flat_fee_units)")
        if self.ceiling_nano <= 0:
            raise BenchmarkError("the spending ceiling must be positive")

    def _ask(self, name: str, prompt: str, cache: dict[str, Call]) -> Call:
        if name in cache:
            return cache[name]
        model = self.models[name]
        cost, raw, attempts = 0, None, 0
        while attempts <= self.retries and raw is None:
            if self.spent_nano + model.worst_case_nano(prompt) > self.ceiling_nano:
                raise _CeilingReached
            attempts += 1
            try:
                reply = model.access.answer(prompt, self.task.task_class)
                spent, text = int(reply.cost_nano), str(reply.text)
                raw = text if text.strip() else None
                self.failed[name] += raw is None
            except Exception as error:  # noqa: BLE001 - any failure of a model call is a missing answer
                spent = int(getattr(error, "cost_nano", 0) or 0)
                self.failed[name] += 1
            cost += spent
            self.spent_nano += spent
        cache[name] = Call(name, raw, self.task.canonical(raw), cost, attempts)
        return cache[name]

    def _alone(self, name: str, prompt: str, cache: dict[str, Call], label: str) -> ArmCase:
        call = self._ask(name, prompt, cache)
        return ArmCase(
            call.answer, self.task.correct(call.answer, label), call.cost_nano, calls=call.attempts, retries=call.attempts - 1
        )

    def _case(self, example: Example) -> CaseResult:
        task, arms = self.task, self.arms
        prompt = task.prompt(example.input)
        cache: dict[str, Call] = {}
        results: dict[str, ArmCase] = {}
        current = task.canonical(example.current)
        results["current"] = ArmCase(current, task.correct(current, example.label), self.current_cost_nano)
        if arms.cheap_alone:
            results["cheap_alone"] = self._alone(arms.cheap_alone, prompt, cache, example.label)
        if arms.low_cost:
            assert self.terms is not None and arms.trusted is not None
            a, b = (self._ask(name, prompt, cache) for name in arms.low_cost)
            mid = trusted = None
            if a.answer is None or a.answer != b.answer:
                if arms.mid:
                    mid = self._ask(arms.mid, prompt, cache)
                if mid is None or mid.answer is None or mid.answer not in (a.answer, b.answer):
                    trusted = self._ask(arms.trusted, prompt, cache)
            settled = settle_checked(self.terms, a, b, mid, trusted, arms.mid is not None, self.markup_bps)
            results["checked"] = ArmCase(**{**settled.__dict__, "correct": task.correct(settled.answer, example.label)})
        if arms.expensive_alone:
            results["expensive_alone"] = self._alone(arms.expensive_alone, prompt, cache, example.label)
        return CaseResult(example, results)

    def run(self, examples: Sequence[Example], excluded: Sequence[Exclusion] = (), submitted: int | None = None) -> dict[str, Any]:
        cases: list[CaseResult] = []
        stopped = ""
        for index, example in enumerate(examples):
            before = self.spent_nano
            try:
                cases.append(self._case(example))
            except _CeilingReached:
                self.dropped_nano = self.spent_nano - before
                stopped = "spending_ceiling"
                break
            if self.progress is not None:
                self.progress(index + 1, len(examples))
        return build_report(
            self.task, cases, excluded=excluded, submitted=len(examples) + len(excluded) if submitted is None else submitted,
            eligible=len(examples), arms=self.arms, models=self.models, terms=self.terms, ceiling_nano=self.ceiling_nano,
            spent_nano=self.spent_nano, dropped_nano=self.dropped_nano, stopped=stopped,
            current_cost_known=self.current_cost_nano is not None, min_eligible=self.min_eligible, failed=self.failed,
        )  # fmt: skip


# ---- statistics ----------------------------------------------------------------------------------


def wilson(successes: int, total: int, z: float = Z95) -> tuple[float, float]:
    """The Wilson score interval of a proportion."""
    if total == 0:
        return 0.0, 1.0
    p = successes / total
    centre = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return max(0.0, (centre - spread) / (1 + z * z / total)), min(1.0, (centre + spread) / (1 + z * z / total))


def difference_interval(k1: int, n1: int, k2: int, n2: int) -> tuple[float, float]:
    """A 95% interval for p1 - p2 built from the two Wilson intervals (Newcombe's method). It treats the
    arms as independent samples; they ran on the same examples, which usually makes it wider than needed."""
    if n1 == 0 or n2 == 0:
        return -1.0, 1.0
    p1, p2 = k1 / n1, k2 / n2
    (l1, u1), (l2, u2) = wilson(k1, n1), wilson(k2, n2)
    return (
        p1 - p2 - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2),
        p1 - p2 + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2),
    )


# ---- scoring -------------------------------------------------------------------------------------


def _round(value: float) -> float:
    return round(value, 4)


def score_arm(
    name: str, cases: Sequence[CaseResult], *, has_current: bool, terms: ContractTerms | None = None
) -> dict[str, Any]:
    """One arm's column of the scorecard. Every count is over the completed examples."""
    rows = [(case, case.arms[name]) for case in cases if name in case.arms]
    n = len(rows)
    correct = sum(arm.correct for _, arm in rows)
    missing = sum(arm.answer is None for _, arm in rows)
    wrong = n - correct - missing
    low, high = wilson(correct, n)
    costs = [arm.cost_nano for _, arm in rows]
    spend = None if any(cost is None for cost in costs) else sum(cost or 0 for cost in costs)
    fees = sum(arm.fee_units for _, arm in rows) * terms.nano_per_unit if name == "checked" and terms else 0
    total = None if spend is None else spend + fees
    out: dict[str, Any] = {
        "arm": name,
        "eligible": n,
        "answered": n - missing,
        "missing": missing,
        "correct": correct,
        "wrong": wrong,
        "critical_wrong": sum(not arm.correct and arm.answer is not None and case.example.severity == "critical" for case, arm in rows),
        "accuracy": _round(correct / n) if n else None,
        "accuracy_interval_95": [_round(low), _round(high)],
        "model_spend_usd": usd(spend),
        "fees_usd": usd(fees) if name == "checked" else None,
        "total_cost_usd": usd(total),
        "cost_per_correct_usd": usd(total // correct) if total is not None and correct else None,
        "calls": sum(arm.calls for _, arm in rows),
        "retries": sum(arm.retries for _, arm in rows),
        "_total_nano": total,
    }  # fmt: skip
    if name == "checked":
        rungs = Counter(arm.rung for _, arm in rows)
        out["decided_by"] = {rung: rungs.get(rung, 0) for rung in ("low_cost", "mid", "trusted", "nobody")}
        out["wrong_agreements"] = sum(arm.pair_agreed and not arm.correct for _, arm in rows)
        gas = terms.gas_nano_per_job if terms else None
        settled = n - rungs.get("nobody", 0)
        out["market_charge_usd"] = usd(sum(arm.charged_units for _, arm in rows) * terms.nano_per_unit) if terms else None
        out["settlement_gas_usd"] = None if gas is None else usd(gas * settled)
        flat = sum(arm.flat_fee_units for _, arm in rows) * terms.nano_per_unit if terms else 0
        # What settling these jobs costs, part by part. The two fees are what the caller pays and are in
        # the total; the gas is the relayer's cost, which the flat fee is there to cover, and is not added.
        out["settlement_cost"] = {
            "jobs_settled": settled,
            "percentage_fee_usd": usd(fees - flat),
            "flat_fee_usd": usd(flat),
            "fees_total_usd": usd(fees),
            "flat_fee_share_of_total_cost": _round(flat / total) if total else None,
            "estimated_gas_usd": None if gas is None else usd(gas * settled),
        }
    if name != "current" and has_current:
        pairs = [(case, case.arms["current"], arm) for case, arm in rows]
        fixed = sum(not before.correct and arm.correct for _, before, arm in pairs)
        new = [case for case, before, arm in pairs if before.correct and not arm.correct]
        baseline = sum(before.correct for _, before, _ in pairs)
        lo, hi = difference_interval(correct, n, baseline, n)
        out["versus_current"] = {
            "changed_answers": sum(before.answer != arm.answer for _, before, arm in pairs),
            "mistakes_fixed": fixed,
            "new_mistakes": len(new),
            "critical_new_mistakes": sum(case.example.severity == "critical" for case in new),
            "accuracy_difference": _round((correct - baseline) / n) if n else None,
            "difference_interval_95": [_round(lo), _round(hi)],
            "distinguishable": bool(n) and (lo > 0 or hi < 0),
        }
    return out


def _add_savings(arm: dict[str, Any], current: dict[str, Any]) -> None:
    versus = arm.get("versus_current")
    if versus is None:
        return
    ours, theirs = arm["_total_nano"], current["_total_nano"]
    savings = None if ours is None or theirs is None else theirs - ours
    versus["savings_usd"] = usd(savings)
    versus["break_even_cost_of_a_new_error_usd"] = (
        usd(savings // versus["new_mistakes"]) if savings is not None and savings > 0 and versus["new_mistakes"] else None
    )


def decide(arms: Mapping[str, dict[str, Any]], *, partial: bool, completed: int, has_current: bool, min_eligible: int) -> dict[str, Any]:
    """The decision, by `DECISION_RULES`. Returns the decision, the rule that made it and the reason."""
    checked, current = arms.get("checked"), arms.get("current")

    def out(decision: str, rule: int, reason: str) -> dict[str, Any]:
        return {"decision": decision, "rule": rule, "reason": reason}

    thin = []
    if partial:
        thin.append("the run stopped at the spending ceiling before every example was run")
    if completed < min_eligible:
        thin.append(f"only {completed} examples were completed and the rules need {min_eligible}")
    if checked is None:
        thin.append("the checked arm was not run")
    if not has_current or current is None:
        thin.append("there are no answers of the current system to compare with")
    elif completed and current["missing"] / completed > MAX_CURRENT_MISSING_SHARE:
        thin.append(f"the current system's answer is missing for {current['missing']} of {completed} examples")
    if thin or checked is None or current is None:
        return out("collect more evidence", 1, "The evidence is thin: " + "; ".join(thin) + ".")
    versus = checked["versus_current"]
    fixed, new, critical = versus["mistakes_fixed"], versus["new_mistakes"], versus["critical_new_mistakes"]
    lo, hi = versus["difference_interval_95"]
    points = f"{versus['accuracy_difference'] * 100:+.1f} points (95% interval {lo * 100:+.1f} to {hi * 100:+.1f})"
    changes = f"it fixed {fixed} of the current system's mistakes and made {new} new ones"
    if critical:
        return out(
            "collect more evidence", 2,
            f"The checked arm made {critical} new mistake(s) on examples of critical severity; {changes}. "
            "Review those cases before any switch.",
        )  # fmt: skip
    if hi < 0:
        return out("keep current", 3, f"The checked arm is measurably less accurate than the current system: {points}; {changes}.")
    if lo > 0:
        return out(
            "test a limited switch", 4,
            f"The checked arm is measurably more accurate than the current system: {points}; {changes}.",
        )  # fmt: skip
    ours, theirs = checked["_total_nano"], current["_total_nano"]
    cheaper = ours is not None and theirs is not None and ours < theirs
    base = f"This sample cannot tell the two apart on accuracy: {points}; {changes}. "
    cost = (
        f"The checked arm cost {checked['total_cost_usd']} USD against {current['total_cost_usd']} USD for these examples."
        if theirs is not None
        else "The current system's cost per call was not given, so no saving can be shown."
    )
    if cheaper and new <= fixed:
        return out("test a limited switch", 5, base + cost + " It is cheaper and made no more new mistakes than it fixed.")
    if cheaper:
        return out("collect more evidence", 5, base + cost + " It is cheaper but made more new mistakes than it fixed.")
    if fixed > new:
        return out("collect more evidence", 5, base + cost + " It fixed more than it broke, but no advantage is established.")
    return out("keep current", 5, base + cost + " There is no measured advantage in accuracy or in cost.")


def changed_answers(cases: Sequence[CaseResult], has_current: bool) -> list[dict[str, Any]]:
    """Every example where an arm's answer differs from the current system's (from the label when there is
    no current column), the most consequential new mistake first: by severity, then by arm."""
    rows: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    for position, case in enumerate(cases):
        before = case.arms["current"]
        others = [name for name in CANDIDATES if name in case.arms]
        reference = before.answer if has_current else case.example.label
        if all(case.arms[name].answer == reference for name in others):
            continue
        new = [name for name in others if has_current and before.correct and not case.arms[name].correct]
        fixed = [name for name in others if has_current and not before.correct and case.arms[name].correct]
        group = 0 if new else 1 if not fixed else 2
        key = (group, SEVERITIES.index(case.example.severity), CANDIDATES.index(new[0]) if new else 0, position)
        answers: dict[str, Any] = {"current": before.answer} if has_current else {}
        answers |= {name: case.arms[name].answer for name in others}
        rows.append((key, {
            "id": case.example.id, "severity": case.example.severity, "input": case.example.input,
            "label": case.example.label, "answers": answers,
            "correct": {name: case.arms[name].correct for name in answers},
            "decided_by": case.arms["checked"].rung if "checked" in case.arms else None,
            "new_mistake_in": new, "fixed_in": fixed,
        }))  # fmt: skip
    return [row for _, row in sorted(rows, key=lambda item: item[0])]


def build_report(
    task: Task, cases: Sequence[CaseResult], *, excluded: Sequence[Exclusion] = (), submitted: int | None = None,
    eligible: int | None = None, arms: Arms | None = None, models: Mapping[str, Model] | None = None,
    terms: ContractTerms | None = None, ceiling_nano: int | None = None, spent_nano: int | None = None,
    dropped_nano: int = 0, stopped: str = "", current_cost_known: bool = False, min_eligible: int = MIN_ELIGIBLE,
    failed: Mapping[str, int] | None = None,
) -> dict[str, Any]:  # fmt: skip
    """The complete report as one JSON-ready dictionary; the Markdown and HTML reports are views of it."""
    completed = len(cases)
    eligible = completed if eligible is None else eligible
    submitted = eligible + len(excluded) if submitted is None else submitted
    has_current = any(case.example.current is not None for case in cases)
    names = [name for name in ARMS if any(name in case.arms for case in cases) and (name != "current" or has_current)]
    scored = {name: score_arm(name, cases, has_current=has_current, terms=terms) for name in names}
    if "current" in scored:
        for arm in scored.values():
            _add_savings(arm, scored["current"])
    partial = bool(stopped)
    decision = decide(scored, partial=partial, completed=completed, has_current=has_current, min_eligible=min_eligible)
    models = models or {}
    live = [name for name in (arms.names() if arms else []) if models[name].live]
    scripted = [name for name in (arms.names() if arms else []) if not models[name].live]
    roles: dict[str, Any] = {}
    if arms is not None:
        roles = {
            "cheap_alone": arms.cheap_alone, "checked": None, "expensive_alone": arms.expensive_alone,
        }  # fmt: skip
        if arms.low_cost:
            roles["checked"] = {"low_cost": list(arms.low_cost), "mid": arms.mid, "trusted": arms.trusted}
    half = Z95 * math.sqrt(0.25 / completed) if completed else 1.0
    limits = [
        (f"{completed} examples were scored. With that many, a measured accuracy is uncertain by up to about "
        f"{half * 100:.0f} points either way (95% interval), and a difference between two arms smaller than "
        f"about {half * math.sqrt(2) * 100:.0f} points cannot be told from chance."),
    ]
    for name in CANDIDATES:
        versus = scored.get(name, {}).get("versus_current")
        if versus is not None and not versus["distinguishable"]:
            limits.append(f"This sample cannot distinguish the {name} arm from the current system on accuracy.")
    if "checked" in scored and scored["checked"]["wrong_agreements"]:
        limits.append(
            f"In {scored['checked']['wrong_agreements']} example(s) both low-cost models agreed on a wrong answer. "
            "Agreement lowers the error rate; it does not prove an answer."
        )
    failed = {name: count for name, count in (failed or {}).items() if count}
    for name, count in failed.items():
        limits.append(
            f"{count} call(s) to {name} gave no answer (an error, an unreadable reply, or a call our spending "
            "limits refused). Every arm that uses it was weaker than usual on those examples."
        )
    if excluded:
        limits.append(f"{len(excluded)} example(s) were excluded and are not in any count; the reasons are listed.")
    limits.append("Labels are taken as given: a wrong label counts a right answer as a mistake.")
    if scripted:
        limits.append(
            "Outputs of " + ", ".join(scripted) + " are scripted or recorded, not live calls: their spend is "
            "computed from the posted prices and a token estimate, and is not a measurement."
        )
    basis = {
        "counts": "measured on the completed examples",
        "model_spend": (
            "measured: every attempt, retry and escalation, from the token usage the endpoint reported, at the "
            "posted prices in the configuration"
            if live and not scripted
            else "computed from posted prices and estimated tokens (scripted or recorded outputs)"
        ),
        "current_cost": "supplied by the buyer per call, not measured" if current_cost_known else "unknown: not supplied",
        "fees": "estimate: the contract's fee rule at the configured terms, with each provider priced at what its model call cost",
        "settlement_gas": "estimate: measured gas per job at the configured base fee; paid by the relayer out of the flat fee, not added to the total",
        "market_charge": "estimate: what the contract would charge the caller, where only providers that matched the final answer are paid",
        "intervals": "95% Wilson score intervals; differences by Newcombe's method from the two Wilson intervals",
    }
    for arm in scored.values():
        del arm["_total_nano"]
    return {
        "schema": SCHEMA,
        "task": task.to_json() | {"catalog": None, "catalog_entries": len(task.catalog)},
        "partial": partial,
        "stopped": stopped or None,
        "counts": {
            "submitted": submitted, "eligible": eligible, "excluded": len(excluded), "completed": completed,
            "not_run": eligible - completed,
            "exclusions": dict(sorted(Counter(item.reason for item in excluded).items())),
        },
        "excluded_ids": [{"id": item.id, "reason": item.reason} for item in excluded],
        "spending": {
            "ceiling_usd": usd(ceiling_nano), "spent_usd": usd(spent_nano),
            "spent_on_the_dropped_example_usd": usd(dropped_nano) if partial else None,
            "note": "what the run itself spent: a model shared by two arms is called once per example and counted in both arms",
        },
        "models": {
            name: {
                "family": model.family, "live": model.live, "input_usd_per_mtok": usd(model.in_nano_per_mtok),
                "output_usd_per_mtok": usd(model.out_nano_per_mtok), "per_call_usd": usd(model.per_call_nano),
                "max_tokens": model.max_tokens, "failed_calls": failed.get(name, 0),
            }
            for name, model in models.items()
        },
        "arms": roles,
        "contract_terms": terms.to_json() if terms else None,
        "scorecard": [scored[name] for name in names],
        "changed_answers": changed_answers(cases, has_current),
        "decision": decision | {"limits": limits},
        "decision_rules": list(DECISION_RULES),
        "basis": basis,
    }


# ---- configuration and the command line ----------------------------------------------------------


@dataclass
class RunConfig:
    arms: Arms
    ceiling_nano: int
    terms: ContractTerms | None
    current_cost_nano: int | None
    models: dict[str, dict[str, Any]]
    retries: int = 1
    markup_bps: int = 0
    min_eligible: int = MIN_ELIGIBLE

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> RunConfig:
        try:
            raw_arms = data["arms"]
            checked = raw_arms.get("checked")
            pair = None
            if checked:
                pair = tuple(str(name) for name in checked["low_cost"])
                if len(pair) != 2:
                    raise BenchmarkError("arms.checked.low_cost names exactly two models")
            arms = Arms(
                cheap_alone=raw_arms.get("cheap_alone"), low_cost=pair, mid=(checked or {}).get("mid"),  # type: ignore[arg-type]
                trusted=(checked or {}).get("trusted"), expensive_alone=raw_arms.get("expensive_alone"),
            )  # fmt: skip
            cost = (data.get("current") or {}).get("cost_usd_per_call")
            return cls(
                arms=arms, ceiling_nano=usd_to_nano(data["ceiling_usd"]),
                terms=ContractTerms.from_json(data["contract"]) if data.get("contract") else None,
                current_cost_nano=None if cost in (None, "") else usd_to_nano(cost),
                models={str(name): dict(spec) for name, spec in data["models"].items()},
                retries=int(data.get("retries", 1)), markup_bps=int(data.get("provider_markup_bps", 0)),
                min_eligible=int(data.get("min_eligible", MIN_ELIGIBLE)),
            )  # fmt: skip
        except KeyError as missing:
            raise BenchmarkError(f"the configuration is missing {missing.args[0]!r}") from None
        except (TypeError, ValueError, AttributeError):
            raise BenchmarkError("the configuration is malformed") from None

    def runner(self, task: Task, models: Mapping[str, Model], progress: Callable[[int, int], None] | None = None) -> Runner:
        return Runner(
            task=task, models=models, arms=self.arms, ceiling_nano=self.ceiling_nano, terms=self.terms,
            current_cost_nano=self.current_cost_nano, retries=self.retries, markup_bps=self.markup_bps,
            min_eligible=self.min_eligible, progress=progress,
        )  # fmt: skip


def build_models(
    specs: Mapping[str, Mapping[str, Any]], task: Task, examples: Sequence[Example], *, base: Path | None = None,
    env: Mapping[str, str] | None = None, http: Any = None,
) -> dict[str, Model]:  # fmt: skip
    """Models from their configuration. Kinds: `mpp` (the default when `kind` is left out: the model is bought
    per call over MPP from a directory service, configured exactly like a wrapped provider's `access` in
    `vw_client.provider_cli`: `service`, `model`, `intent`, `max_tokens`, `payer_key_env` and the three spending
    `limits`), `openai` (an OpenAI-compatible endpoint; the API key is read from the environment variable named
    by `api_key_env` and from nowhere else) and `recorded` (a JSONL file of `{id, output}` rows; `base` must be
    given). Any other access is passed to `Runner` directly."""
    env = os.environ if env is None else env
    models: dict[str, Model] = {}
    for name, spec in specs.items():
        kind = str(spec.get("kind") or "mpp")
        prices = (usd_to_nano(spec.get("input_usd_per_mtok", 0)), usd_to_nano(spec.get("output_usd_per_mtok", 0)))
        max_tokens = int(spec.get("max_tokens", 256))
        access: Access
        if kind == "openai":
            from .provider_server import ANSWER_SYSTEM_PROMPT, OpenAICompatibleAccess

            key_name = str(spec.get("api_key_env") or "")
            if not key_name or not env.get(key_name):
                raise BenchmarkError(f"model {name!r}: set the environment variable named by api_key_env")
            if prices == (0, 0):
                raise BenchmarkError(f"model {name!r}: give its posted prices; the spending ceiling is enforced from them")
            access = OpenAICompatibleAccess(
                base_url=str(spec["base_url"]), api_key=env[key_name], model=str(spec["model"]),
                in_nano_per_mtok=prices[0], out_nano_per_mtok=prices[1], max_tokens=max_tokens, http=http,
            )  # fmt: skip
            overhead = len(ANSWER_SYSTEM_PROMPT.encode()) + 64
        elif kind == "recorded":
            if base is None:
                raise BenchmarkError("recorded models are not accepted here")
            by_id = {str(row["id"]): str(row.get("output") or "") for row in read_rows(base / str(spec["path"]))}
            outputs = {task.prompt(example.input): by_id.get(example.id, "") for example in examples}
            access = ScriptedAccess(
                outputs, in_nano_per_mtok=prices[0], out_nano_per_mtok=prices[1], tokens_out=int(spec.get("tokens_out", 40))
            )
            overhead = 0
        elif kind == "mpp":
            access, per_call = _mpp_access(name, spec, env)
            overhead = 256
            if prices == (0, 0) and not spec.get("per_call_usd"):
                # Without posted token prices the ceiling is enforced from the most one call may be charged.
                spec = {**spec, "per_call_usd": str(Decimal(per_call) / 1_000_000)}
        else:
            raise BenchmarkError(f"model {name!r}: kind must be mpp, openai or recorded")
        models[name] = Model(
            name=name, access=access, family=str(spec.get("family") or name), in_nano_per_mtok=prices[0],
            out_nano_per_mtok=prices[1], max_tokens=max_tokens, per_call_nano=usd_to_nano(spec.get("per_call_usd", 0)),
            overhead_tokens=overhead, live=kind in ("openai", "mpp"),
        )  # fmt: skip
    return models


def _mpp_access(name: str, spec: Mapping[str, Any], env: Mapping[str, str]) -> tuple[Access, int]:
    """An MPP upstream built by the provider CLI's own `build_access`, and the per-call spending limit in base
    units (6 decimals). Every payment goes through that access's spending gate and daily ledger."""
    try:
        from .provider_cli import ConfigError as AccessConfigError
        from .provider_cli import build_access
    except ImportError as error:  # pragma: no cover - the market and mpp extras are not installed
        raise BenchmarkError(f"model {name!r}: MPP access needs the 'market' and 'mpp' extras ({error})") from None
    config = {key: value for key, value in spec.items() if key not in ("kind", "family", "input_usd_per_mtok",
              "output_usd_per_mtok", "per_call_usd", "tokens_out")}  # fmt: skip
    try:
        access, _, _ = build_access({**config, "kind": "mpp"}, env)
    except (AccessConfigError, KeyError, ValueError) as error:
        raise BenchmarkError(f"model {name!r}: {error}") from None
    return access, int((spec.get("limits") or {}).get("per_call_max") or 0)


def write_reports(report: Mapping[str, Any], out: Path) -> list[Path]:
    from .benchmark_report import render_html, render_markdown

    out.mkdir(parents=True, exist_ok=True)
    files = {
        "report.json": json.dumps(report, indent=1, ensure_ascii=False) + "\n",
        "report.md": render_markdown(report),
        "report.html": render_html(report),
    }
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")
    return [out / name for name in files]


def run_files(examples_path: Path, task_path: Path, config_path: Path, out: Path, *, quiet: bool = False) -> dict[str, Any]:
    task = Task.from_json(json.loads(task_path.read_text(encoding="utf-8")), task_path.parent)
    config = RunConfig.from_json(json.loads(config_path.read_text(encoding="utf-8")))
    rows = read_rows(examples_path)
    examples, excluded = prepare(rows, task)
    used = {name: config.models[name] for name in config.arms.names() if name in config.models}
    models = build_models(used, task, examples, base=config_path.parent)

    def progress(done: int, total: int) -> None:
        if not quiet:
            print(f"\r{done} of {total} examples", end="", file=sys.stderr, flush=True)

    report = config.runner(task, models, progress).run(examples, excluded, submitted=len(rows))
    if not quiet:
        print(file=sys.stderr)
    write_reports(report, out)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    from .benchmark_report import render_scorecard_text

    parser = argparse.ArgumentParser(prog="python -m vw_client.benchmark", description="Benchmark reviewed examples across arms.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run a benchmark and write report.json, report.md and report.html")
    run.add_argument("--examples", type=Path, required=True, help="JSONL or CSV: id, input, label, current, severity")
    run.add_argument("--task", type=Path, required=True, help="the task definition (JSON)")
    run.add_argument("--config", type=Path, required=True, help="models, arms, prices, ceiling, contract terms (JSON)")
    run.add_argument("--out", type=Path, required=True, help="directory for the reports")
    demo = commands.add_parser("demo", help="generate a synthetic dataset with scripted models and run it offline")
    demo.add_argument("--case", choices=("orders", "invoices"), required=True)
    demo.add_argument("--out", type=Path, required=True)
    demo.add_argument("--seed", type=int, default=1)
    demo.add_argument("--examples", type=int, default=100)
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            from .benchmark_demo import write_demo

            directory = write_demo(args.case, args.out, seed=args.seed, count=args.examples)
            report = run_files(directory / "examples.jsonl", directory / "task.json", directory / "config.json", args.out, quiet=True)
        else:
            report = run_files(args.examples, args.task, args.config, args.out)
    except BenchmarkError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(render_scorecard_text(report))
    print(f"reports written to {args.out}")
    return 3 if report["partial"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
