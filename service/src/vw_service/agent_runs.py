"""Serial prepaid runs. Mutations share the wallet's existing database write transaction.

The run limits customer debits on the agent route. On-chain authorization and the
provider's compensation remain per job. No prompt, model output or user identifier
is stored here. A step key remains spent after the answer cache expires.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .db import Connection
from .errors import ApiError

SCHEMA = """
CREATE TABLE IF NOT EXISTS prepaid_runs (
    scope TEXT PRIMARY KEY, ceiling BIGINT NOT NULL, spent BIGINT NOT NULL DEFAULT 0,
    active_job TEXT UNIQUE, reserved BIGINT NOT NULL DEFAULT 0, paused BIGINT NOT NULL DEFAULT 0,
    task TEXT, first_provider TEXT, second_provider TEXT
);
CREATE TABLE IF NOT EXISTS prepaid_steps (
    retry_key TEXT PRIMARY KEY, job_id TEXT UNIQUE NOT NULL
);
"""


@dataclass(frozen=True)
class RunTerms:
    run_id: str
    limit_micro: int
    max_step_micro: int


def scope_of(wallet: int, run_id: str) -> str:
    return hashlib.sha256(f"agent:{wallet}:{run_id}".encode()).hexdigest()


def reserve_in(
    con: Connection, wallet: int, terms: RunTerms, job: str, retry: str, price: int, task: str
) -> tuple[bytes, ...]:
    if price <= 0 or price > terms.max_step_micro:
        raise ApiError(409, "step_over_budget", "the current price exceeds the step allowance", price=price)
    if con.execute("SELECT 1 FROM prepaid_steps WHERE retry_key = ?", (retry,)).fetchone():
        raise ApiError(
            409, "agent_step_closed", "step already recorded, result unavailable; reconcile before continuing"
        )
    scope = scope_of(wallet, terms.run_id)
    con.execute(
        "INSERT INTO prepaid_runs (scope, ceiling) VALUES (?, ?) ON CONFLICT (scope) DO NOTHING",
        (scope, terms.limit_micro),
    )
    row = con.execute(
        "SELECT ceiling, spent, active_job, paused, task, first_provider, second_provider"
        " FROM prepaid_runs WHERE scope = ?",
        (scope,),
    ).fetchone()
    assert row is not None
    limit, spent, active, paused, last_task, first, second = row
    if limit != terms.limit_micro:
        raise ApiError(409, "run_limit_changed", "a run's limit is fixed by its first admitted step")
    if paused:
        raise ApiError(409, "run_paused", "an earlier attempt is uncertain; reconcile before continuing")
    if active is not None:
        raise ApiError(409, "run_busy", "finish the previous step before submitting another")
    if price > limit - spent:
        raise ApiError(402, "run_limit", "step exceeds the remaining run budget", remaining_micro=limit - spent)
    con.execute("UPDATE prepaid_runs SET active_job = ?, reserved = ? WHERE scope = ?", (job, price, scope))
    con.execute("INSERT INTO prepaid_steps (retry_key, job_id) VALUES (?, ?)", (retry, job))
    if last_task == task and first and second:
        return bytes.fromhex(first), bytes.fromhex(second)
    return ()


def finish_in(
    con: Connection, job: str, *, paid: bool, uncertain: bool, pair: tuple[bytes, ...] = (), task: str = ""
) -> None:
    """Consume or release only the active hold. A second finish has no effect."""
    con.execute(
        "UPDATE prepaid_runs SET spent = spent + CASE WHEN ? THEN reserved ELSE 0 END, reserved = 0, active_job = NULL, paused = ?,"
        " task = ?, first_provider = ?, second_provider = ? WHERE active_job = ?",
        (paid, int(uncertain), task, pair[0].hex() if pair else None, pair[1].hex() if pair else None, job),
    )


def status_in(con: Connection, wallet: int, run_id: str) -> dict[str, int | bool]:
    row = con.execute(
        "SELECT ceiling, spent, reserved, paused FROM prepaid_runs WHERE scope = ?", (scope_of(wallet, run_id),)
    ).fetchone()
    if row is None:
        raise ApiError(404, "unknown_run", "no such run")
    limit, spent, held, paused = row
    return {
        "limit_micro": limit,
        "spent_micro": spent,
        "held_micro": held,
        "remaining_micro": limit - spent - held,
        "paused": bool(paused),
    }
