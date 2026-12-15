"""Replay recorded model outputs through the real contracts on a throwaway local Anvil node.

    python -m vw_client.chain_replay [--calls PATH] [--limit 30] [--seed 0] [--mode best-pair] [--pool 5]

Starts anvil on a free loopback port, deploys the contracts, runs the replay and prints gas per job
by step. Local only: nothing is sent to any other node.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

from web3 import Web3

from .anvil import find_anvil, running_anvil
from .chain import DEFAULT_ARTIFACTS, ChainBackend, deploy_local
from .model import Address
from .replay import DEFAULT_CALLS, FEE_BPS, POOLS, TRUSTED_MODEL, ReplayRun, TaskTypesUnavailable, run_replay

# Display rows: label -> ChainBackend step names summed into it.
STEPS: dict[str, tuple[str, ...]] = {
    "open sequence": ("createJob", "openJob", "approve", "fund"),
    "  createJob": ("createJob",),
    "  openJob": ("openJob",),
    "  approve": ("approve",),
    "  fund": ("fund",),
    "commits": ("commit",),
    "reveals": ("reveal",),
    "trusted submit": ("submitTrusted",),
    "finalize": ("finalize",),
    "total": ("createJob", "openJob", "approve", "fund", "commit", "reveal", "submitTrusted", "finalize"),
}


@dataclass(frozen=True)
class GasRow:
    outcome: str
    step: str
    jobs: int
    mean: int
    low: int
    high: int


def chain_replay(
    w3: Web3, path: Path, seed: int, mode: str, pool: tuple[str, ...], limit: int | None, artifacts: Path
) -> tuple[ReplayRun, ChainBackend]:
    accounts = [bytes.fromhex(account[2:]) for account in w3.eth.accounts]
    names = ("caller", *pool, TRUSTED_MODEL)
    if len(accounts) < len(names) + 2:
        raise RuntimeError(f"need {len(names) + 2} node accounts, have {len(accounts)}")
    admin, treasury = accounts[0], accounts[1]
    book: dict[str, Address] = dict(zip(names, accounts[2:], strict=False))
    backend = deploy_local(w3, admin=admin, treasury=treasury, fee_bps=FEE_BPS, artifacts=artifacts)
    run = run_replay(path, seed, mode, pool, backend=backend, addresses=book, limit=limit)
    return run, backend


def gas_table(run: ReplayRun, backend: ChainBackend) -> list[GasRow]:
    rows: list[GasRow] = []
    for outcome in ("agreed", "resolved", "refunded", "all"):
        jobs = [row.job_id for row in run.rows if outcome in (row.outcome, "all")]
        if not jobs:
            continue
        used = [backend.gas_by_step(job_id) for job_id in jobs]
        for label, steps in STEPS.items():
            values = [sum(gas.get(step, 0) for step in steps) for gas in used]
            if any(values):
                rows.append(GasRow(outcome, label, len(jobs), round(statistics.mean(values)), min(values), max(values)))
    return rows


def format_table(rows: list[GasRow]) -> list[str]:
    lines = [f"{'outcome':<9} {'step':<15} {'jobs':>4} {'mean gas':>10} {'min':>10} {'max':>10}"]
    lines += [f"{r.outcome:<9} {r.step:<15} {r.jobs:>4} {r.mean:>10} {r.low:>10} {r.high:>10}" for r in rows]
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_client.chain_replay", description=__doc__.splitlines()[0])
    parser.add_argument("--calls", type=Path, default=DEFAULT_CALLS)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--mode", choices=("ranked", "best-pair"), default="best-pair")
    parser.add_argument("--pool", type=int, choices=sorted(POOLS), default=5)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS)
    args = parser.parse_args(argv)
    if find_anvil() is None:
        print("skipped: anvil is not installed")
        return 0
    if not args.calls.exists():
        print(f"calls file not found: {args.calls}")
        return 1
    with running_anvil() as url:
        try:
            run, backend = chain_replay(
                Web3(Web3.HTTPProvider(url)), args.calls, args.seed, args.mode, POOLS[args.pool], args.limit,
                args.artifacts,
            )  # fmt: skip
        except TaskTypesUnavailable as error:
            print(f"skipped: {error}")
            return 0
    print(f"chain replay on local anvil (mode {args.mode}, pool {args.pool}, seed {args.seed}, limit {args.limit})")
    print("\n".join(run.lines()))
    print("\n".join(format_table(gas_table(run, backend))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
