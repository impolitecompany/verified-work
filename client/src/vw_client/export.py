"""Write a replay as one JSON file that an explorer page can render.

    python -m vw_client.export out.json [--calls PATH] [--seed N] [--mode ranked|best-pair] [--pool 3|5]

Money is integer 6-decimal units. Hashes and addresses are 0x hex strings.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .replay import (
    BUDGET,
    CHAIN_ID,
    DEFAULT_CALLS,
    FEE_BPS,
    POOLS,
    TRUSTED_MODEL,
    ReplayRun,
    TaskTypesUnavailable,
    model_address,
    run_replay,
)

SCHEMA = "vw-replay-export/1"


def _hex(data: bytes | None) -> str | None:
    return None if data is None else "0x" + data.hex()


def build_export(run: ReplayRun, source: str = "") -> dict[str, Any]:
    providers: list[dict[str, Any]] = []
    for model in (*run.pool, TRUSTED_MODEL):
        records = [p for p in run.providers if p.model == model]
        jobs, passes = sum(p.jobs for p in records), sum(p.passes for p in records)
        providers.append(
            {
                "model": model,
                "address": _hex(model_address(model)),
                "role": "trusted" if model == TRUSTED_MODEL else "cheap",
                "jobs": jobs,
                "passes": passes,
                "passRate": passes / jobs if jobs else None,
                "smoothedPassRate": (passes + 1) / (jobs + 2),  # SPEC section 5
                "price": records[0].price if records else None,
                "earned": run.earned.get(model, 0),
                "records": [
                    {
                        "taskClass": _hex(p.task_class),
                        "label": p.label,
                        "jobs": p.jobs,
                        "passes": p.passes,
                        "passRate": p.passes / p.jobs if p.jobs else None,
                        "price": p.price,
                    }
                    for p in records
                ],
            }
        )
    jobs_out = [
        {
            "id": row.job_id,
            "task": row.task,
            "taskType": row.task_type,
            "taskClass": _hex(row.task_class),
            "pair": list(row.pair),
            "outcome": row.outcome,
            "agreed": row.outcome == "agreed",
            "escalated": row.outcome != "agreed",
            "finalAnswerHash": _hex(row.answer_hash),
            "correct": row.correct,
            "budget": BUDGET,
            "charges": row.charges,
            "charged": sum(row.charges.values()),
            "receipts": row.receipts,
            "fee": row.fee,
            "refund": row.refund,
            "modelCostUsd": round(row.model_cost_usd, 6),
        }
        for row in run.rows
    ]
    count = len(run.rows)
    graded = [row for row in run.rows if row.correct is not None]
    market_usd = sum(row.model_cost_usd for row in run.rows)
    totals = {
        "jobs": count,
        "agreed": run.count("agreed"),
        "escalated": run.count("resolved") + run.count("refunded"),
        "resolved": run.count("resolved"),
        "refunded": run.count("refunded"),
        "agreedShare": run.count("agreed") / count if count else None,
        "graded": len(graded),
        "correct": sum(bool(row.correct) for row in graded),
        "agreedButWrong": sum(row.outcome == "agreed" and not row.correct for row in graded),
        "budget": BUDGET * count,
        "charged": sum(sum(row.charges.values()) for row in run.rows),
        "providerReceipts": sum(sum(row.receipts.values()) for row in run.rows),
        "treasuryFees": sum(row.fee for row in run.rows),
        "refunds": sum(row.refund for row in run.rows),
        "modelCostUsd": {
            "market": round(market_usd, 6),  # solve calls the jobs actually used
            "trustedOnEveryTask": round(run.trusted_only_usd, 6),  # baseline: no market
            "saving": round(run.trusted_only_usd - market_usd, 6),
        },
    }
    return {
        "schema": SCHEMA,
        "source": source,
        "mode": run.mode,
        "seed": run.seed,
        "config": {
            "chainId": CHAIN_ID,
            "feeBps": FEE_BPS,
            "budgetPerJob": BUDGET,
            "trustedModel": TRUSTED_MODEL,
            "cheapPool": list(run.pool),
            "bestPairs": {kind: list(pair) for kind, pair in sorted(run.best_pairs.items())},
            "note": "Prices and budget are replay constants; modelCostUsd comes from the recorded calls.",
        },
        "providers": providers,
        "jobs": jobs_out,
        "totals": totals,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_client.export", description="Export a replay as JSON.")
    parser.add_argument("out", type=Path)
    parser.add_argument("--calls", type=Path, default=DEFAULT_CALLS)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--mode", choices=("ranked", "best-pair"), default="ranked")
    parser.add_argument("--pool", type=int, choices=sorted(POOLS), default=None)
    args = parser.parse_args(argv)
    pool = POOLS[args.pool if args.pool is not None else (5 if args.mode == "best-pair" else 3)]
    if not args.calls.exists():
        print(f"calls file not found: {args.calls}")
        return 1
    try:
        run = run_replay(args.calls, args.seed, args.mode, pool)
    except TaskTypesUnavailable as error:
        print(f"skipped: {error}")
        return 0
    data = build_export(run, source=args.calls.name)
    args.out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    totals = data["totals"]
    print(f"wrote {args.out}: {totals['jobs']} jobs, {totals['agreed']} agreed, {totals['escalated']} escalated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
