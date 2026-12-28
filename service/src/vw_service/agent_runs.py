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
    active_job TEXT UNIQUE, reserved BIGINT NOT NULL DEFAULT 0, pause_id TEXT,
    task TEXT, first_provider TEXT, second_provider TEXT
);
CREATE TABLE IF NOT EXISTS prepaid_steps (
    retry_key TEXT PRIMARY KEY, job_id TEXT UNIQUE NOT NULL
);
"""


Status = int | bool | str | None


@dataclass(frozen=True)
class RunTerms:
    run_id: str
    limit_micro: int
    max_step_micro: int


def scope_of(wallet: int, run_id: str) -> str:
    return hashlib.sha256(f"agent:{wallet}:{run_id}".encode()).hexdigest()


def check_step_in(con: Connection, retry: str) -> None:
    """Raises when the step was recorded before and its result is gone. Also run before the debit, so that a wallet
    with no credit left is not told to add some for a step that cannot run again."""
    if con.execute("SELECT 1 FROM prepaid_steps WHERE retry_key = ?", (retry,)).fetchone():
        raise ApiError(
            409, "agent_step_closed", "step already recorded, result unavailable; reconcile before continuing"
        )


def reserve_in(
    con: Connection, wallet: int, terms: RunTerms, job: str, retry: str, price: int, task: str
) -> tuple[bytes, ...]:
    if price <= 0 or price > terms.max_step_micro:
        raise ApiError(409, "step_over_budget", "the current price exceeds the step allowance", price=price)
    check_step_in(con, retry)
    scope = scope_of(wallet, terms.run_id)
    con.execute(
        "INSERT INTO prepaid_runs (scope, ceiling) VALUES (?, ?) ON CONFLICT (scope) DO NOTHING",
        (scope, terms.limit_micro),
    )
    row = con.execute(
        "SELECT ceiling, spent, active_job, pause_id, task, first_provider, second_provider"
        " FROM prepaid_runs WHERE scope = ?",
        (scope,),
    ).fetchone()
    assert row is not None
    limit, spent, active, paused, last_task, first, second = row
    if limit != terms.limit_micro:
        raise ApiError(409, "run_limit_changed", "a run's limit is fixed by its first admitted step")
    if paused is not None:
        raise ApiError(409, "run_paused", "an earlier step was interrupted; check the run, then resume it")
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
    con: Connection, job: str, *, paid: bool, uncertain: bool, reopen: bool = False, pair: tuple[bytes, ...] = (),
    task: str = "",
) -> None:  # fmt: skip
    """Consume or release only the active hold. A second finish has no effect. `uncertain` pauses the run, and the
    pause bears the id of this job. `reopen`: the step ended before any work, so its key is free for the same
    request again."""
    done = con.execute(
        "UPDATE prepaid_runs SET spent = spent + CASE WHEN ? THEN reserved ELSE 0 END, reserved = 0, active_job = NULL, pause_id = ?,"
        " task = ?, first_provider = ?, second_provider = ? WHERE active_job = ?",
        (paid, job if uncertain else None, task, pair[0].hex() if pair else None, pair[1].hex() if pair else None, job),
    ).rowcount
    if done == 1 and reopen and not paid:
        con.execute("DELETE FROM prepaid_steps WHERE job_id = ?", (job,))


def resume_in(con: Connection, wallet: int, run_id: str, pause_id: str) -> tuple[dict[str, Status], bool]:
    """Lifts the pause `pause_id` names, once the wallet's owner has checked the run: (state, whether this call
    lifted it). Limit, spend and closed steps stay as they are. A request that arrives late cannot lift a newer
    pause, and one sent twice changes nothing the second time."""
    scope = scope_of(wallet, run_id)
    row = con.execute("SELECT active_job, pause_id FROM prepaid_runs WHERE scope = ?", (scope,)).fetchone()
    if row is not None and row[0] is not None:
        raise ApiError(409, "run_busy", "a step is still pending; wait for it before resuming")
    if row is not None and row[1] is not None and row[1] != pause_id:
        raise ApiError(409, "stale_resume", "the run is paused by another interruption; read its status and check that one")
    lifted = con.execute(
        "UPDATE prepaid_runs SET pause_id = NULL WHERE scope = ? AND pause_id = ?", (scope, pause_id)
    ).rowcount
    return status_in(con, wallet, run_id), lifted == 1


def status_in(con: Connection, wallet: int, run_id: str) -> dict[str, Status]:
    row = con.execute(
        "SELECT ceiling, spent, reserved, pause_id FROM prepaid_runs WHERE scope = ?", (scope_of(wallet, run_id),)
    ).fetchone()
    if row is None:
        raise ApiError(404, "unknown_run", "no such run")
    limit, spent, held, paused = row
    return {
        "limit_micro": limit,
        "spent_micro": spent,
        "held_micro": held,
        "remaining_micro": limit - spent - held,
        "paused": paused is not None,
        "pause_id": paused,
    }
