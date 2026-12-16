"""Synthetic demo data for the benchmark: two datasets with labels that are right by construction, and
scripted model behaviours, so that the whole flow runs offline.

    orders     an emailed order line -> the catalog id, with pack-size traps ("1 case of 12" where the
               catalog has EACH and CASE12) and unit traps (24 loose units that are not a case)
    invoices   an invoice or credit note -> the balance due, with partial payments (total is not the
               balance) and credit notes (the balance is negative)

Nothing here is real data or a measurement of any model. The four scripted models and the "current
system" make mistakes at set rates: the first low-cost model falls for traps at `trap_rate`, the second
shares part of those mistakes (so some wrong answers are agreed on), the mid model falls for few and the
trusted model for almost none. Every draw is a hash of the seed, the example and the model, so a seed
always gives the same files. The prices in the generated configuration are invented round numbers.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODELS = ("cheap_a", "cheap_b", "mid", "trusted")

PRODUCTS = (
    ("OATMLK", "Oat milk 1 L carton", 12),
    ("COLA330", "Cola can 330 ml", 24),
    ("TOM400", "Chopped tomatoes 400 g tin", 6),
    ("ESPBEAN", "Espresso beans 1 kg bag", 6),
    ("NAPWHT", "Paper napkins white, pack of 100", 12),
    ("OLVOIL", "Olive oil 750 ml bottle", 6),
    ("RICEBAS", "Basmati rice 1 kg bag", 10),
    ("SOAPHND", "Hand soap 500 ml pump", 12),
)


@dataclass(frozen=True)
class DemoSet:
    task: dict[str, Any]
    rows: list[dict[str, Any]]  # id, input, label, current, severity, and `kind` (which trap, for tests)
    outputs: dict[str, dict[str, str]]  # model -> example id -> output text ("" is a failed call)
    config: dict[str, Any]
    catalog: tuple[tuple[str, str], ...] = ()


def _draw(seed: int, *parts: object) -> float:
    digest = hashlib.sha256(("|".join(str(part) for part in (seed, *parts))).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _pick(seed: int, options: tuple[Any, ...] | list[Any], *parts: object) -> Any:
    return options[int(_draw(seed, *parts) * len(options))]


def _config(case: str) -> dict[str, Any]:
    def model(family: str, price_in: str, price_out: str, tokens_out: int) -> dict[str, Any]:
        return {
            "kind": "recorded", "family": family, "input_usd_per_mtok": price_in, "output_usd_per_mtok": price_out,
            "tokens_out": tokens_out, "max_tokens": 256,
        }  # fmt: skip

    models = {
        "cheap_a": model("vendor-a", "0.10", "0.40", 40),
        "cheap_b": model("vendor-b", "0.15", "0.60", 40),
        "mid": model("vendor-c", "0.80", "4.00", 60),
        "trusted": model("vendor-d", "3.00", "15.00", 120),
    }
    for name, spec in models.items():
        spec["path"] = f"recorded/{name}.jsonl"
    return {
        "note": f"Demo configuration for the synthetic {case} dataset. Prices are invented; outputs are scripted.",
        "ceiling_usd": "1.00",
        "current": {"cost_usd_per_call": "0.004"},
        "contract": {
            "fee_bps": 200, "flat_fee_units": 500, "token_decimals": 6, "gas_per_job": 102970, "base_fee_wei": 600000000,
            "source": "demo values, equal to the Tempo testnet deployment as read on 2026-12-15",
        },
        "models": models,
        "arms": {
            "cheap_alone": "cheap_a",
            "checked": {"low_cost": ["cheap_a", "cheap_b"], "mid": "mid", "trusted": "trusted"},
            "expensive_alone": "trusted",
        },
    }


def _answers(seed: int, ident: str, trap: bool, right: str, trap_answer: str, other: str, trap_rate: float) -> dict[str, str]:
    """What each scripted model and the current system answer for one example. `trap_answer` is the
    plausible wrong value, `other` an unrelated wrong value (two models that pick it do not agree on it)."""

    def fails(model: str, on_trap: float, otherwise: float) -> bool:
        return _draw(seed, ident, model) < (on_trap if trap else otherwise)

    a_wrong = fails("cheap_a", trap_rate, 0.02)
    # The second low-cost model shares part of the first one's trap mistakes: partly correlated errors.
    b_wrong = _draw(seed, ident, "cheap_b") < ((0.55 if a_wrong else 0.12) if trap else 0.03)
    out = {
        "cheap_a": trap_answer if a_wrong else right,
        "cheap_b": (trap_answer if trap else other) if b_wrong else right,
        "mid": trap_answer if fails("mid", 0.10, 0.01) else right,
        "trusted": trap_answer if fails("trusted", 0.03, 0.0) else right,
        "current": trap_answer if fails("current", 0.08, 0.01) else right,
    }
    if _draw(seed, ident, "cheap_b", "silent") < 0.02:
        out["cheap_b"] = ""  # a failed call: retried, then a missing answer
    if _draw(seed, ident, "cheap_a", "form") < 0.02:
        out["cheap_a"] = "see above"  # not an allowed form: counts as no answer
    return out


def orders(seed: int = 1, count: int = 100, trap_rate: float = 0.40) -> DemoSet:
    catalog = tuple(
        entry
        for code, name, pack in PRODUCTS
        for entry in ((f"{code}-EACH", f"{name}, single unit"), (f"{code}-CASE{pack}", f"{name}, case of {pack}"))
    )
    rows: list[dict[str, Any]] = []
    outputs: dict[str, dict[str, str]] = {name: {} for name in MODELS}
    for index in range(count):
        ident = f"ord-{index + 1:03d}"
        code, name, pack = _pick(seed, PRODUCTS, ident, "product")
        each, case = f"{code}-EACH", f"{code}-CASE{pack}"
        quantity = 1 + int(_draw(seed, ident, "quantity") * 8)
        roll = _draw(seed, ident, "kind")
        short = name.split(",")[0]
        if roll < 0.30:
            kind, label, trap_answer = "plain_each", each, case
            line = _pick(seed, (f"{quantity} x {short}", f"{short}, qty {quantity}", f"please send {quantity} {short}"), ident, "text")
        elif roll < 0.50:
            kind, label, trap_answer = "plain_case", case, each
            line = _pick(seed, (f"{quantity} cases {short} ({pack} per case)", f"{short}, {quantity} x case of {pack}"), ident, "text")
        elif roll < 0.85:
            kind, label, trap_answer = "pack_size_trap", case, each
            line = _pick(
                seed,
                (
                    f"{quantity} case of {pack} {short}" if quantity == 1 else f"{quantity} cases of {pack} {short}",
                    f"{short} x{pack * quantity} ({quantity} cs)",
                    f"{pack * quantity} {short}, that is {quantity} full case{'s' if quantity > 1 else ''}",
                ),
                ident, "text",
            )  # fmt: skip
        else:
            kind, label, trap_answer = "unit_trap", each, case
            line = _pick(
                seed,
                (
                    f"{pack} {short}, loose singles, do not send a sealed case",
                    f"{pack} units of {short} picked individually (shelf refill, not a case)",
                ),
                ident, "text",
            )  # fmt: skip
        trap = kind.endswith("trap")
        other_code = _pick(seed, [p[0] for p in PRODUCTS if p[0] != code], ident, "other")
        answers = _answers(seed, ident, trap, label, trap_answer, f"{other_code}-EACH", trap_rate)
        severity = "critical" if kind == "pack_size_trap" and quantity >= 5 else _pick(seed, ("high", "normal", "normal", "normal", "low"), ident, "sev")
        rows.append({
            "id": ident, "input": f"Order PO-{4100 + index}, line {1 + index % 7}: {line}", "label": label,
            "current": answers["current"], "severity": severity, "kind": kind,
        })  # fmt: skip
        for model in MODELS:
            outputs[model][ident] = answers[model]
    task = {
        "name": "Order line to catalog id (synthetic demo)",
        "instruction": "Match the order line to the one catalog entry that should be shipped. Mind the pack size: "
        "a case and a single unit of the same product are different entries.",
        "field": "catalog id",
        "answer_format": "one id from the catalog, nothing else",
        "rule": "catalog",
        "catalog_file": "catalog.csv",
    }
    return DemoSet(task, rows, outputs, _config("orders"), catalog)


def _amount(cents: int, style: int) -> str:
    whole, part = divmod(abs(cents), 100)
    plain, grouped = f"{whole}.{part:02d}", f"{whole:,}.{part:02d}"
    text = (grouped, f"${grouped}", f"{plain} USD", plain)[style % 4]
    return f"-{text}" if cents < 0 else text


def invoices(seed: int = 1, count: int = 100, trap_rate: float = 0.35) -> DemoSet:
    rows: list[dict[str, Any]] = []
    outputs: dict[str, dict[str, str]] = {name: {} for name in MODELS}
    for index in range(count):
        ident = f"inv-{index + 1:03d}"
        style = int(_draw(seed, ident, "style") * 4)
        net = 2_000 + int(_draw(seed, ident, "net") * 900_000)
        tax = net * 8 // 100
        total = net + tax
        roll = _draw(seed, ident, "kind")
        customer = _pick(seed, ("Harbor Cafe", "Linden Dental", "Ostrow Freight", "Pine Street Books"), ident, "customer")
        head = f"Bill to: {customer}\nNet: {_amount(net, style)}\nTax 8%: {_amount(tax, style)}\n"
        if roll < 0.45:
            kind, balance, trap_cents = "plain", total, net
            text = f"INVOICE {7000 + index}\n{head}Total: {_amount(total, style)}\nTerms: 30 days"
        elif roll < 0.80:
            kind = "partial_payment"
            paid = total * (20 + int(_draw(seed, ident, "paid") * 60)) // 100
            balance, trap_cents = total - paid, total
            text = (
                f"INVOICE {7000 + index}\n{head}Total: {_amount(total, style)}\n"
                f"Payment received, thank you: {_amount(paid, style)}\nBalance due: {_amount(balance, style)}"
            )
        else:
            kind, balance, trap_cents = "credit_note", -total, total
            text = (
                f"CREDIT NOTE {900 + index} (against invoice {6000 + index})\n{head}"
                f"Total credit: {_amount(total, style)}\nThis amount reduces what you owe."
            )
        trap = kind != "plain"
        forms = (_amount(balance, 0), _amount(balance, 1), _amount(balance, 3))
        right = _pick(seed, forms, ident, "form")
        answers = _answers(seed, ident, trap, right, _amount(trap_cents, 3), _amount(tax, 3), trap_rate)
        if kind == "credit_note" and answers["trusted"] == right and _draw(seed, ident, "brackets") < 0.5:
            answers["trusted"] = f"({_amount(-balance, 0)})"  # accounting brackets: the same number
        severity = "critical" if total >= 800_000 else "high" if total >= 400_000 else "normal"
        rows.append({
            "id": ident, "input": text, "label": _amount(balance, 3), "current": answers["current"], "severity": severity,
            "kind": kind,
        })  # fmt: skip
        for model in MODELS:
            outputs[model][ident] = answers[model]
    task = {
        "name": "Invoice balance due (synthetic demo)",
        "instruction": "Read the document and return the amount the customer still owes after payments. "
        "A credit note reduces what is owed: its balance is negative.",
        "field": "balance due",
        "answer_format": "a number with two decimals; negative for a credit",
        "rule": "numeric",
        "tolerance": "0.005",
    }
    return DemoSet(task, rows, outputs, _config("invoices"))


def demo_set(case: str, seed: int = 1, count: int = 100) -> DemoSet:
    if case not in ("orders", "invoices"):
        raise ValueError("case must be orders or invoices")
    return orders(seed, count) if case == "orders" else invoices(seed, count)


def write_demo(case: str, out: Path, seed: int = 1, count: int = 100) -> Path:
    """Writes the dataset, task, configuration and recorded outputs under `out`; returns `out`."""
    data = demo_set(case, seed, count)
    (out / "recorded").mkdir(parents=True, exist_ok=True)

    def jsonl(rows: list[dict[str, Any]]) -> str:
        return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)

    (out / "examples.jsonl").write_text(jsonl([{k: v for k, v in row.items() if k != "kind"} for row in data.rows]), encoding="utf-8")
    (out / "task.json").write_text(json.dumps(data.task, indent=1) + "\n", encoding="utf-8")
    (out / "config.json").write_text(json.dumps(data.config, indent=1) + "\n", encoding="utf-8")
    if data.catalog:
        (out / "catalog.csv").write_text("".join(f"{item},{text}\n" for item, text in data.catalog), encoding="utf-8")
    for model, by_id in data.outputs.items():
        (out / "recorded" / f"{model}.jsonl").write_text(jsonl([{"id": k, "output": v} for k, v in by_id.items()]), encoding="utf-8")
    return out
