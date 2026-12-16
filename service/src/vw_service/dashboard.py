"""The savings dashboard: `GET /v1/dashboard` (JSON) and `GET`/`POST /dashboard` (one self-contained page).

Everything is computed from the account's own records for a period of 7 or 30 days: billed jobs
(`job_costs`), shadow jobs and the credit ledger. Accuracy is computed only from labelled shadow jobs, with a
95% Wilson interval and the sample size, and is marked as too small a sample below `MIN_SAMPLE` labels. Our
execution cost is never shown to a customer; the operator sees it with `admin dashboard`.

No `from __future__ import annotations` here, for the reason given in `app.py`.
"""

import html
from collections.abc import Callable
from typing import Annotated, Any
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from vw_client.benchmark import wilson

from .config import micro_to_usd_str
from .errors import ApiError
from .sessions import Sessions
from .shadow import ShadowStore
from .store import DAY, KeyRow, Store

MIN_SAMPLE = 30
PERIODS = (7, 30)
RUNGS = ("low_cost", "mid", "trusted", "nobody")


class JobsOut(BaseModel):
    answers: int = Field(description="completed /v1/answers jobs billed in the period")
    shadow_jobs: int
    shadow_jobs_done: int


class CostOut(BaseModel):
    shadow_jobs_with_reported_cost: int
    their_reported_cost_usd: str = Field(description="your system's cost per call as reported, summed over those jobs")
    our_price_usd: str = Field(description="our price for the same jobs")
    savings_usd: str
    savings_per_job_usd: str | None
    billed_usd: str = Field(description="everything billed in the period, answers and shadow jobs")
    note: str


class AgreementOut(BaseModel):
    compared: int
    agreed: int
    rate: float | None
    note: str


class RungOut(BaseModel):
    jobs: int
    share: float | None


class EscalationOut(BaseModel):
    jobs: int
    by_rung: dict[str, RungOut] = Field(description="low_cost, mid, trusted, nobody")


class AccuracyPartOut(BaseModel):
    correct: int
    labelled: int
    rate: float | None
    interval_95: list[float] | None = Field(description="Wilson score interval; null without labels")


class AccuracyOut(BaseModel):
    labelled: int
    ours: AccuracyPartOut
    theirs: AccuracyPartOut
    min_sample: int
    sample_too_small: bool
    note: str


class ChangedOut(BaseModel):
    id: str
    external_id: str | None
    created_at: int
    task: str = Field(description="the first 300 characters")
    their_answer: str | None
    our_answer: str | None
    decided_by: str | None
    label: str | None


class CreditOut(BaseModel):
    balance_usd: str
    trial_usd: str
    paid_usd: str
    spent_in_period_usd: str
    trial_spent_in_period_usd: str
    burn_per_day_usd: str
    days_left_at_this_rate: float | None


class DashboardOut(BaseModel):
    period_days: int
    since: int
    generated_at: int
    account_id: int | None
    jobs: JobsOut
    cost: CostOut
    agreement: AgreementOut
    escalation: EscalationOut
    accuracy: AccuracyOut
    recent_changed_answers: list[ChangedOut]
    credit: CreditOut


def _usd_nano(nano: int) -> str:
    sign = "-" if nano < 0 else ""
    whole, frac = divmod(abs(nano), 1_000_000_000)
    return f"{sign}{whole}.{frac:09d}"


def _rate(part: int, whole: int) -> float | None:
    return None if whole == 0 else part / whole


def _accuracy(correct: int, total: int) -> dict[str, Any]:
    if total == 0:
        return {"correct": 0, "labelled": 0, "rate": None, "interval_95": None}
    low, high = wilson(correct, total)
    return {"correct": correct, "labelled": total, "rate": correct / total, "interval_95": [round(low, 4), round(high, 4)]}


def dashboard_data(
    store: Store, shadows: ShadowStore, key: KeyRow, days: int, *, recent: int = 10, include_cost: bool = False
) -> dict[str, Any]:
    """The dashboard's numbers for the account of `key` over the last `days` days."""
    if days not in PERIODS:
        raise ApiError(422, "bad_period", "days must be 7 or 30", allowed=list(PERIODS))
    now = store.now()
    since = now - days * DAY
    key_ids = store.account_key_ids(key.id)
    marks = ",".join("?" for _ in key_ids)
    with store.database.begin(False) as con:
        billed = con.execute(
            f"SELECT kind, decided_by, price_micro, cost_nano FROM job_costs WHERE key_id IN ({marks}) AND created_at >= ?"
            " AND refunded = 0",
            (*key_ids, since),
        ).fetchall()
    rows = shadows.rows(key_ids, since)
    done = [row for row in rows if row.status in ("done", "deleted", "expired") and row.agree is not None]
    completed = [row for row in done if row.decided_by not in (None, "nobody")]

    # Cost: like with like, only over shadow jobs for which the customer said what its own call cost.
    costed = [row for row in completed if row.their_cost_nano is not None]
    theirs_nano = sum(row.their_cost_nano or 0 for row in costed)
    ours_price_nano = sum(row.price_micro for row in costed) * 1000
    answers = [r for r in billed if str(r[0]) == "answer"]
    cost: dict[str, Any] = {
        "shadow_jobs_with_reported_cost": len(costed),
        "their_reported_cost_usd": _usd_nano(theirs_nano),
        "our_price_usd": _usd_nano(ours_price_nano),
        "savings_usd": _usd_nano(theirs_nano - ours_price_nano),
        "savings_per_job_usd": _usd_nano((theirs_nano - ours_price_nano) // len(costed)) if costed else None,
        "billed_usd": micro_to_usd_str(sum(int(r[2]) for r in billed)),
        "note": "savings compare the customer's reported cost per call with our price, over the same shadow jobs",
    }
    if include_cost:
        cost["our_execution_cost_usd"] = _usd_nano(sum(int(r[3]) for r in billed))
        cost["margin_usd"] = _usd_nano(sum(int(r[2]) * 1000 - int(r[3]) for r in billed))

    # Escalation: every completed checked job, answers and shadow jobs alike.
    deciders = [str(r[1]) for r in billed]
    by_rung = {rung: {"jobs": deciders.count(rung), "share": _rate(deciders.count(rung), len(deciders))} for rung in RUNGS}

    labelled = [row for row in rows if row.labelled]
    ours_scored = [row for row in labelled if row.ours_correct is not None]
    accuracy = {
        "labelled": len(labelled),
        "ours": _accuracy(sum(1 for r in ours_scored if r.ours_correct), len(ours_scored)),
        "theirs": _accuracy(sum(1 for r in labelled if r.theirs_correct), len(labelled)),
        "min_sample": MIN_SAMPLE,
        "sample_too_small": len(labelled) < MIN_SAMPLE,
        "note": "computed only from shadow jobs you labelled; no labels, no accuracy"
        if not labelled
        else (f"fewer than {MIN_SAMPLE} labels: the interval is wide and the rates are not a reliable comparison"
              if len(labelled) < MIN_SAMPLE else "95% Wilson intervals"),
    }  # fmt: skip

    changed: list[dict[str, Any]] = []
    for row in rows:
        if len(changed) >= recent:
            break
        if row.agree is False and row.content is not None and row.content.get("our_answer") is not None:
            changed.append({
                "id": row.id, "external_id": row.external_id, "created_at": row.created_at,
                "task": str(row.content.get("task", ""))[:300], "their_answer": row.content.get("their_answer"),
                "our_answer": row.content.get("our_answer"), "decided_by": row.decided_by, "label": row.content.get("label"),
            })  # fmt: skip

    current = store.get_key(key.id)
    assert current is not None
    spent, spent_trial = store.spent_since(key.id, since)
    burn = spent / days
    credit = {
        "balance_usd": micro_to_usd_str(current.balance_micro),
        "trial_usd": micro_to_usd_str(current.trial_micro),
        "paid_usd": micro_to_usd_str(current.paid_micro),
        "spent_in_period_usd": micro_to_usd_str(spent),
        "trial_spent_in_period_usd": micro_to_usd_str(spent_trial),
        "burn_per_day_usd": micro_to_usd_str(round(burn)),
        "days_left_at_this_rate": None if burn == 0 else round(current.balance_micro / burn, 1),
    }
    return {
        "period_days": days,
        "since": since,
        "generated_at": now,
        "account_id": current.account_id,
        "jobs": {"answers": len(answers), "shadow_jobs": len(rows), "shadow_jobs_done": len(done)},
        "cost": cost,
        "agreement": {
            "compared": len(completed),
            "agreed": sum(1 for row in completed if row.agree),
            "rate": _rate(sum(1 for row in completed if row.agree), len(completed)),
            "note": "shadow jobs that completed: our answer against your system's answer, canonical forms equal",
        },
        "escalation": {"jobs": len(deciders), "by_rung": by_rung},
        "accuracy": accuracy,
        "recent_changed_answers": changed,
        "credit": credit,
    }


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def render(data: dict[str, Any]) -> str:
    e = html.escape
    acc = data["accuracy"]

    def acc_line(name: str, part: dict[str, Any]) -> str:
        if part["rate"] is None:
            return f"<tr><td>{name}</td><td colspan=\"2\">no labels</td></tr>"
        low, high = part["interval_95"]
        return f"<tr><td>{name}</td><td>{_pct(part['rate'])} ({part['correct']} of {part['labelled']})</td><td>{_pct(low)} to {_pct(high)}</td></tr>"

    cost, credit = data["cost"], data["credit"]
    rung_rows = "".join(
        f"<tr><td>{e(rung)}</td><td>{v['jobs']}</td><td>{_pct(v['share'])}</td></tr>" for rung, v in data["escalation"]["by_rung"].items()
    )
    changed = "".join(
        "<tr>" + "".join(f"<td>{e(str(item.get(k) if item.get(k) is not None else ''))}</td>" for k in ("task", "their_answer", "our_answer", "decided_by", "label")) + "</tr>"
        for item in data["recent_changed_answers"]
    ) or "<tr><td colspan=\"5\">none in this period</td></tr>"
    periods = " ".join(
        f"<strong>{d} days</strong>" if d == data["period_days"] else f'<a href="/dashboard?days={d}">{d} days</a>' for d in PERIODS
    )
    own_cost = (
        f"<tr><th>Our execution cost</th><td>{e(cost['our_execution_cost_usd'])} USD</td></tr>" if "our_execution_cost_usd" in cost else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Savings dashboard</title>
<style>
body{{font:15px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#111;background:#fff}}
h1{{font-size:1.4rem}}h2{{font-size:1.1rem;margin-top:2rem;border-bottom:1px solid #ccc}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:.25rem .5rem;border-bottom:1px solid #eee;vertical-align:top}}
th{{font-weight:600}}.note{{color:#555;font-size:.9rem}}td{{word-break:break-word}}
</style></head><body>
<h1>Savings dashboard, last {data["period_days"]} days</h1>
<p>{periods}</p>
<h2>Jobs</h2><table>
<tr><th>Answers billed</th><td>{data["jobs"]["answers"]}</td></tr>
<tr><th>Shadow jobs</th><td>{data["jobs"]["shadow_jobs"]} ({data["jobs"]["shadow_jobs_done"]} done)</td></tr></table>
<h2>Cost</h2><table>
<tr><th>Your system's reported cost</th><td>{e(cost["their_reported_cost_usd"])} USD over {cost["shadow_jobs_with_reported_cost"]} shadow jobs</td></tr>
<tr><th>Our price for the same jobs</th><td>{e(cost["our_price_usd"])} USD</td></tr>
<tr><th>Savings</th><td>{e(cost["savings_usd"])} USD</td></tr>
<tr><th>Billed in the period</th><td>{e(cost["billed_usd"])} USD</td></tr>{own_cost}</table>
<p class="note">{e(cost["note"])}</p>
<h2>Agreement with your system</h2>
<p>{_pct(data["agreement"]["rate"])} ({data["agreement"]["agreed"]} of {data["agreement"]["compared"]} compared)</p>
<h2>Which rung decided</h2><table><tr><th>Rung</th><th>Jobs</th><th>Share</th></tr>{rung_rows}</table>
<h2>Accuracy against your labels</h2>
<table><tr><th>System</th><th>Correct</th><th>95% interval</th></tr>{acc_line("Checked pipeline", acc["ours"])}{acc_line("Your system", acc["theirs"])}</table>
<p class="note">{acc["labelled"]} labelled. {e(acc["note"])}</p>
<h2>Most recent changed answers</h2>
<table><tr><th>Task</th><th>Your answer</th><th>Our answer</th><th>Decided by</th><th>Label</th></tr>{changed}</table>
<h2>Credit</h2><table>
<tr><th>Balance</th><td>{e(credit["balance_usd"])} USD (trial {e(credit["trial_usd"])}, paid {e(credit["paid_usd"])})</td></tr>
<tr><th>Spent in the period</th><td>{e(credit["spent_in_period_usd"])} USD, of which trial {e(credit["trial_spent_in_period_usd"])}</td></tr>
<tr><th>Burn rate</th><td>{e(credit["burn_per_day_usd"])} USD per day; {credit["days_left_at_this_rate"] if credit["days_left_at_this_rate"] is not None else "n/a"} days left at this rate</td></tr></table>
</body></html>"""


LOGIN = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Savings dashboard</title>
<style>body{font:15px/1.5 system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem;color:#111}
input,button{font:inherit;padding:.4rem}input{width:100%;box-sizing:border-box}</style></head><body>
<h1>Savings dashboard</h1><form method="post" action="/dashboard"><p><label>API key<br>
<input type="password" name="key" autocomplete="off" required></label></p>
<p><button name="days" value="30">Open, last 30 days</button> <button name="days" value="7">Last 7 days</button></p></form>
</body></html>"""

HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def add_dashboard_routes(
    app: FastAPI, *, store: Store, shadows: ShadowStore, recent: int, require_account: Callable[..., KeyRow],
    limit_ip: Callable[..., str], key_from_text: Callable[[str], KeyRow | None], session_cookie: str,
    sessions: Sessions,
) -> None:  # fmt: skip
    """The JSON for the frontend, and a minimal page. The page's form login turns a key into a session
    cookie; no key is ever written into a page."""
    Account = Annotated[KeyRow, Depends(require_account)]
    IpSubject = Annotated[str, Depends(limit_ip)]

    @app.get("/v1/dashboard", response_model=DashboardOut)
    def dashboard_json(key: Account, days: Annotated[int, Query(description="7 or 30")] = 30) -> dict[str, Any]:
        """The account's savings, agreement, escalation, accuracy against labels and credit for 7 or 30 days.
        API key or session. Our execution cost is never included."""
        return dashboard_data(store, shadows, key, days, recent=recent)

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    def dashboard_page(request: Request, _: IpSubject, days: Annotated[int, Query()] = 30) -> HTMLResponse:
        """With an `Authorization: Bearer` key or a session, the page; without, a form that asks for the key
        (POST, so the key never appears in a URL) and signs in."""
        if not request.headers.get("authorization") and not request.cookies.get(session_cookie):
            return HTMLResponse(LOGIN, headers=HEADERS)
        key = require_account(request, _)
        return HTMLResponse(render(dashboard_data(store, shadows, key, days, recent=recent)), headers=HEADERS)

    @app.post("/dashboard", include_in_schema=False)
    async def dashboard_form(request: Request, _: IpSubject) -> Response:
        """The login form: a valid account key starts a session and redirects to the page."""
        if sessions.browser_origin(request) is not True:
            raise ApiError(403, "cross_site_request", "sign in from this service's own page")
        fields = parse_qs((await request.body()).decode("utf-8", errors="replace"))
        raw_key = fields.get("key", [""])[0].strip()
        try:
            days = int(fields.get("days", ["30"])[0])
        except ValueError:
            days = 30
        key = key_from_text(raw_key) if raw_key else None
        if key is None:
            raise ApiError(401, "invalid_api_key", "the API key is not valid")
        if key.account_id is None:
            raise ApiError(
                409, "no_account", "this key belongs to no account; send it as an Authorization header to GET /dashboard"
            )
        cookie, _session = sessions.start(key.account_id)
        response = RedirectResponse(f"/dashboard?days={days if days in PERIODS else 30}", status_code=303)
        sessions.set_cookie(response, cookie)
        return response
