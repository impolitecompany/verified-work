"""Views of a benchmark report (the dictionary `vw_client.benchmark.build_report` returns): Markdown, one
self-contained HTML page with no external assets, and a plain-text scorecard for the terminal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

ARM_TITLES = {
    "current": "Current system",
    "cheap_alone": "Low-cost model alone",
    "checked": "Checked pipeline",
    "expensive_alone": "Expensive model alone",
}
RUNG_TITLES = {"low_cost": "the low-cost pair agreed", "mid": "the mid model", "trusted": "the trusted model", "nobody": "nobody"}


def _show(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _interval(pair: Sequence[float] | None, signed: bool = False) -> str:
    if pair is None:
        return "n/a"
    form = "{:+.1f}" if signed else "{:.1f}"
    return f"{form.format(pair[0] * 100)} to {form.format(pair[1] * 100)}"


def _money(value: str | None) -> str:
    return "unknown" if value is None else f"${value}"


def scorecard_rows(report: Mapping[str, Any]) -> tuple[list[str], list[list[str]]]:
    """The scorecard as a header and rows of text: one column per arm, one row per measure."""
    arms: list[Mapping[str, Any]] = list(report["scorecard"])
    counts = report["counts"]

    def row(title: str, cell: Any) -> list[str]:
        return [title, *(cell(arm) for arm in arms)]

    def versus(key: str, form: Any = _show) -> Any:
        return lambda arm: form(arm["versus_current"][key]) if arm.get("versus_current") else "-"

    def checked_only(cell: Any) -> Any:
        return lambda arm: cell(arm) if arm["arm"] == "checked" else "-"

    rows = [
        row("Eligible examples scored", lambda arm: str(arm["eligible"])),
        row("Excluded (not scored)", lambda arm: str(counts["excluded"])),
        row("Missing answer", lambda arm: str(arm["missing"])),
        row("Correct", lambda arm: str(arm["correct"])),
        row("Accuracy", lambda arm: _percent(arm["accuracy"])),
        row("Accuracy, 95% interval (%)", lambda arm: _interval(arm["accuracy_interval_95"])),
        row("Final wrong", lambda arm: str(arm["wrong"])),
        row("Critical wrong", lambda arm: str(arm["critical_wrong"])),
        row("Existing mistakes fixed", versus("mistakes_fixed")),
        row("New mistakes introduced", versus("new_mistakes")),
        row("New mistakes, critical", versus("critical_new_mistakes")),
        row("Answers changed from current", versus("changed_answers")),
        row("Accuracy difference to current", versus("accuracy_difference", lambda v: f"{v * 100:+.1f} points")),
        row("Difference, 95% interval (points)", versus("difference_interval_95", lambda v: _interval(v, True))),
        row("Distinguishable from current", versus("distinguishable")),
        row("Wrong agreements (pair agreed, wrong)", checked_only(lambda arm: str(arm["wrong_agreements"]))),
        row("Decided by the low-cost pair", checked_only(lambda arm: str(arm["decided_by"]["low_cost"]))),
        row("Escalated to the mid model", checked_only(lambda arm: str(arm["decided_by"]["mid"]))),
        row("Escalated to the trusted model", checked_only(lambda arm: str(arm["decided_by"]["trusted"]))),
        row("Unresolved", checked_only(lambda arm: str(arm["decided_by"]["nobody"]))),
        row("Model calls (retries)", lambda arm: "-" if arm["arm"] == "current" else f"{arm['calls']} ({arm['retries']})"),
        row("Model spend, every attempt", lambda arm: _money(arm["model_spend_usd"])),
        row("Settlement: percentage fee (estimate)", checked_only(lambda arm: _money(arm["settlement_cost"]["percentage_fee_usd"]))),
        row("Settlement: flat fee (estimate)", checked_only(lambda arm: _money(arm["settlement_cost"]["flat_fee_usd"]))),
        row("Settlement: fees, total", checked_only(lambda arm: _money(arm["fees_usd"]))),
        row(
            "Settlement: gas (estimate, not in total)",
            checked_only(lambda arm: "n/a" if arm["settlement_cost"]["estimated_gas_usd"] is None else _money(arm["settlement_cost"]["estimated_gas_usd"])),
        ),
        row(
            "Flat fee as a share of total cost",
            checked_only(lambda arm: _percent(arm["settlement_cost"]["flat_fee_share_of_total_cost"])),
        ),
        row("Total cost", lambda arm: _money(arm["total_cost_usd"])),
        row("Total cost per correct result", lambda arm: _money(arm["cost_per_correct_usd"])),
        row("Saving against current", versus("savings_usd", _money)),
        row("Break-even cost of a new error", versus("break_even_cost_of_a_new_error_usd", lambda v: "n/a" if v is None else f"${v}")),
    ]
    return ["Measure", *(ARM_TITLES[arm["arm"]] for arm in arms)], rows


def _status(report: Mapping[str, Any]) -> str:
    counts = report["counts"]
    if not report["partial"]:
        return f"Complete: {counts['completed']} of {counts['eligible']} eligible examples were run."
    return (
        f"PARTIAL REPORT: the run stopped at the spending ceiling of ${report['spending']['ceiling_usd']} after "
        f"{counts['completed']} of {counts['eligible']} eligible examples. {counts['not_run']} were not run. "
        "Every number below covers the completed examples only."
    )


def _notes(report: Mapping[str, Any]) -> list[str]:
    basis, spending, terms = report["basis"], report["spending"], report.get("contract_terms")
    notes = [
        f"Counts: {basis['counts']}.",
        f"Model spend: {basis['model_spend']}.",
        f"Current system's cost: {basis['current_cost']}.",
        f"Fees: {basis['fees']}.",
        f"Intervals: {basis['intervals']}.",
        f"The run itself spent ${spending['spent_usd']} under a ceiling of ${spending['ceiling_usd']} ({spending['note']}).",
    ]
    if terms:
        notes.append(
            f"Contract terms used: fee {terms['fee_bps']} basis points, flat fee {terms['flat_fee_units']} units "
            f"(${terms['flat_fee_usd']}) per settled job" + (f"; source: {terms['source']}." if terms["source"] else ".")
        )
    checked = next((arm for arm in report["scorecard"] if arm["arm"] == "checked"), None)
    if checked and checked.get("settlement_gas_usd") is not None:
        notes.append(f"Settlement gas for these jobs: ${checked['settlement_gas_usd']} ({basis['settlement_gas']}).")
    if checked and checked.get("market_charge_usd") is not None:
        notes.append(f"Market charge for these jobs: ${checked['market_charge_usd']} ({basis['market_charge']}).")
    if report["decision"].get("limits"):
        notes.append(
            "Break-even cost of a new error: the saving against current divided by the number of new mistakes, "
            "before giving any value to the mistakes fixed. A switch pays only if a new mistake costs you less than that."
        )
    return notes


def render_scorecard_text(report: Mapping[str, Any]) -> str:
    header, rows = scorecard_rows(report)
    widths = [max(len(line[index]) for line in [header, *rows]) for index in range(len(header))]
    lines = [_status(report), ""]
    for line in [header, *rows]:
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip())
    decision = report["decision"]
    lines += ["", f"Decision: {decision['decision']} (rule {decision['rule']})", f"Reason: {decision['reason']}"]
    return "\n".join(lines)


def _answer(value: Any) -> str:
    return "(no answer)" if value is None else str(value)


def _changed(report: Mapping[str, Any]) -> tuple[list[str], list[list[str]]]:
    entries = report["changed_answers"]
    arms = [name for name in ARM_TITLES if any(name in entry["answers"] for entry in entries)]
    header = ["Example", "Severity", "Effect", "Label", *(ARM_TITLES[name] for name in arms), "Decided by", "Input"]
    rows = []
    for entry in entries:
        effect = (
            "new mistake in " + ", ".join(ARM_TITLES[name].lower() for name in entry["new_mistake_in"])
            if entry["new_mistake_in"]
            else "fixed by " + ", ".join(ARM_TITLES[name].lower() for name in entry["fixed_in"])
            if entry["fixed_in"]
            else "changed"
        )
        answers = [
            _answer(entry["answers"].get(name)) + ("" if entry["correct"].get(name) else " [wrong]") if name in entry["answers"] else "-"
            for name in arms
        ]
        rows.append([
            entry["id"], entry["severity"], effect, entry["label"], *answers,
            RUNG_TITLES.get(entry["decided_by"] or "", "-"), entry["input"],
        ])  # fmt: skip
    return header, rows


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " / ")


def _md_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(_md_cell(cell) for cell in row) + " |" for row in rows]
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    decision, counts = report["decision"], report["counts"]
    lines = [f"# Benchmark report: {report['task']['name']}", "", _status(report), ""]
    lines += ["## Decision summary", "", f"**Decision:** {decision['decision']}", "", f"**Reason:** {decision['reason']}", "", "**Limits:**", ""]
    lines += [f"- {limit}" for limit in decision["limits"]]
    lines += ["", f"Made by rule {decision['rule']} of the decision rules below, not by a model.", "", "## Scorecard", ""]
    lines += _md_table(*scorecard_rows(report))
    lines += ["", "### Measured and estimated", ""] + [f"- {note}" for note in _notes(report)]
    lines += ["", "## Examples", ""]
    lines.append(
        f"Submitted {counts['submitted']}, eligible {counts['eligible']}, excluded {counts['excluded']}, "
        f"completed {counts['completed']}, not run {counts['not_run']}."
    )
    if counts["exclusions"]:
        lines += ["", "| Exclusion reason | Examples |", "|---|---|"]
        lines += [f"| {_md_cell(reason)} | {count} |" for reason, count in counts["exclusions"].items()]
    header, rows = _changed(report)
    lines += ["", "## Changed answers", ""]
    if rows:
        lines.append("New mistakes first, by severity and then by arm; then other changes; then mistakes fixed.")
        lines += ["", *_md_table(header, rows)]
    else:
        lines.append("No answer changed.")
    lines += ["", "## Decision rules", ""] + [f"{rule}" for rule in report["decision_rules"]]
    lines += ["", "## Task", "", f"- Field: {report['task']['field']}", f"- Rule: {report['task']['rule']}"]
    if report["task"].get("tolerance") is not None:
        lines.append(f"- Tolerance: {report['task']['tolerance']}")
    return "\n".join(lines) + "\n"


_STYLE = """
body{font:15px/1.45 Georgia,'Times New Roman',serif;color:#111;background:#fff;max-width:1100px;margin:2em auto;padding:0 1em}
h1{font-size:1.6em;margin-bottom:.2em}h2{font-size:1.2em;margin-top:1.8em;border-bottom:1px solid #999;padding-bottom:.2em}
table{border-collapse:collapse;width:100%;font:13px/1.35 Arial,Helvetica,sans-serif;margin:.6em 0}
th,td{border:1px solid #bbb;padding:4px 7px;text-align:left;vertical-align:top}th{background:#eee}
td.n{text-align:right;white-space:nowrap}.box{border:2px solid #111;padding:.8em 1em;margin:1em 0}
.partial{border:2px solid #111;background:#eee;padding:.6em 1em;font-weight:bold}
.input{white-space:pre-wrap;font:12px/1.3 Menlo,Consolas,monospace;max-width:28em}.small{font-size:.88em;color:#333}
@media print{body{margin:0;max-width:none}h2{page-break-after:avoid}tr{page-break-inside:avoid}.page{page-break-after:always}}
"""


def _html_table(header: Sequence[str], rows: Sequence[Sequence[str]], last_class: str = "") -> str:
    out = ["<table><thead><tr>" + "".join(f"<th>{escape(cell)}</th>" for cell in header) + "</tr></thead><tbody>"]
    for row in rows:
        cells = []
        for index, cell in enumerate(row):
            kind = last_class if last_class and index == len(row) - 1 else ("n" if 0 < index and not last_class else "")
            cells.append(f'<td class="{kind}">{escape(cell)}</td>' if kind else f"<td>{escape(cell)}</td>")
        out.append("<tr>" + "".join(cells) + "</tr>")
    return "".join(out) + "</tbody></table>"


def render_html(report: Mapping[str, Any]) -> str:
    """One printable page: no scripts, no fonts, images or styles loaded from anywhere."""
    decision, counts = report["decision"], report["counts"]
    name = escape(str(report["task"]["name"]))
    parts = [
        "<!DOCTYPE html>",
        f'<html lang="en"><head><meta charset="utf-8"><title>Benchmark report: {name}</title><style>{_STYLE}</style></head><body>',
        f"<h1>Benchmark report: {name}</h1>",
        f'<p class="{"partial" if report["partial"] else "small"}">{escape(_status(report))}</p>',
        '<div class="page"><h2>Decision summary</h2><div class="box">',
        f"<p><strong>Decision:</strong> {escape(decision['decision'])}</p>",
        f"<p><strong>Reason:</strong> {escape(decision['reason'])}</p>",
        "<p><strong>Limits:</strong></p><ul>" + "".join(f"<li>{escape(limit)}</li>" for limit in decision["limits"]) + "</ul>",
        f'<p class="small">Made by rule {decision["rule"]} of the decision rules at the end of this report, not by a model.</p></div></div>',
        "<h2>Scorecard</h2>",
        _html_table(*scorecard_rows(report)),
        "<h2>Measured and estimated</h2><ul>" + "".join(f"<li>{escape(note)}</li>" for note in _notes(report)) + "</ul>",
        "<h2>Examples</h2>",
        (f"<p>Submitted {counts['submitted']}, eligible {counts['eligible']}, excluded {counts['excluded']}, "
        f"completed {counts['completed']}, not run {counts['not_run']}.</p>"),
    ]
    if counts["exclusions"]:
        parts.append(_html_table(["Exclusion reason", "Examples"], [[reason, str(count)] for reason, count in counts["exclusions"].items()]))
    header, rows = _changed(report)
    parts.append("<h2>Changed answers</h2>")
    if rows:
        parts.append('<p class="small">New mistakes first, by severity and then by arm; then other changes; then mistakes fixed.</p>')
        parts.append(_html_table(header, rows, last_class="input"))
    else:
        parts.append("<p>No answer changed.</p>")
    parts.append("<h2>Decision rules</h2>" + "".join(f"<p>{escape(rule)}</p>" for rule in report["decision_rules"]))
    task = report["task"]
    parts.append(f"<h2>Task</h2><p>Field: {escape(str(task['field']))}. Rule: {escape(str(task['rule']))}.</p>")
    parts.append("</body></html>")
    return "\n".join(parts) + "\n"
