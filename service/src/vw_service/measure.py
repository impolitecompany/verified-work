"""The measurement run: the recorded tasks through the whole market on this machine.

    python -m vw_service.measure --dry-run
    python -m vw_service.measure --confirm-spend --daily-cap-usd 3.00 --per-call-max-usd 0.02 \\
        --session-deposit-cap-usd 1.00 --tasks 180 --out measure.json

What runs: a relayer and five wrapped reference providers on localhost (three low-cost models of
three vendor families, a middle rung, a trusted provider). Every task goes through the full signed
protocol and settles in the in-memory mirror of the settlement contract; no settlement transaction
exists in either mode (the contract is not deployed on Tempo mainnet and the chain backend refuses
mainnet). Every job is recorded with origin `operator`: it is the operator's own traffic.

`--dry-run` answers from the recorded model calls and pays nothing. Without it the providers buy each
answer from a directory service over MPP with the wallet named by `--payer-key-env`: real payments on
Tempo mainnet, one per model call with the default `charge` intent. That mode refuses to start
without `--confirm-spend` and all three caps, and the caps hold for the five providers together.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from vw_client.bids import StandingBid
from vw_client.canonical import answer_hash
from vw_client.mpp_directory import MODEL_IDS, quoted_amount
from vw_client.provider_cli import ConfigError, build_access, serve_in_thread
from vw_client.provider_server import JobCheck, Limits, ProviderNode, create_provider_app
from vw_client.replay import TRUSTED_MODEL
from vw_client.selection_eval import FAMILIES, MIDDLE_MODEL
from vw_client.settlement import LocalSigner, from_hex, to_hex
from vw_client.settlement_backend import MemorySettlement

from .config import OUSD, MarketConfig, Settings
from .market_api import market_settings
from .market_store import MarketStore
from .relayer import Relayer
from .store import Store

LOW_COST = ("openai-gpt-oss-120b", "deepseek-v4-flash", "google-gemma-3-27b-it")
FEE_BPS = 200
BUDGET = 60_000  # base units a job may cost at most: 0.06 USD
CREDIT = 10**12  # in-memory credit of the throwaway caller; stands for nothing real


class SkewedClock:
    """Wall time plus an offset. The offset only ever moves the in-memory settlement forward: in a dry
    run between jobs (so quotes and standing bids refresh as they would over hours), and at the end of
    any run past the reveal deadlines, so jobs with a missing reveal can settle."""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


def usd_units(text: str) -> int:
    try:
        units = Decimal(text) * 1_000_000
    except InvalidOperation:
        raise argparse.ArgumentTypeError("a decimal amount of USD, for example 2.50") from None
    if units <= 0 or units != units.to_integral_value():
        raise argparse.ArgumentTypeError("above zero, at most 6 decimal places")
    return int(units)


def worst_case(models: tuple[str, ...], max_tokens: int, intent: str, tasks: int) -> dict[str, Any]:
    """computed: every job calling two low-cost models, the middle and the trusted one, each at the
    recorded 402 quote for that model and token limit."""
    quotes = {m: quoted_amount("openrouter", MODEL_IDS[m], max_tokens, intent) for m in (*models, MIDDLE_MODEL, TRUSTED_MODEL)}
    known = all(q is not None for q in quotes.values())
    low = sorted((quotes[m] or 0 for m in models), reverse=True)[:2]
    per_job = sum(low) + (quotes[MIDDLE_MODEL] or 0) + (quotes[TRUSTED_MODEL] or 0)
    return {"quotes_units": quotes, "all_quotes_known": known, "per_job_units": per_job, "run_units": per_job * tasks}


def run(args: argparse.Namespace, env: Mapping[str, str]) -> dict[str, Any]:
    from vw_client.selection_eval import load

    data = load()
    if data is None:
        raise ConfigError("the recorded tasks are not on this machine (see AGENT_ECONOMY_DIR)")
    from vw_client.replay import DEFAULT_CALLS, load_task_records

    records = load_task_records(DEFAULT_CALLS.resolve().parent.parent, max(data.tasks) + 1)
    assert records is not None
    order = sorted(data.tasks)
    random.Random(f"measure-{args.seed}").shuffle(order)
    order = order[: args.tasks]

    ledger = None
    if not args.dry_run:
        from vw_client.mpp_access import SpendLedger, SpendLimits

        ledger = SpendLedger(SpendLimits(args.daily_cap_usd, args.per_call_max_usd, args.session_deposit_cap_usd))

    token = from_hex(OUSD, 20)
    caller, treasury = LocalSigner(os.urandom(32)), LocalSigner(os.urandom(32))  # throwaway: exist only in this process
    clock = SkewedClock()
    backend = MemorySettlement(treasury=treasury.address, fee_bps=FEE_BPS, clock=clock)
    backend.set_token_allowed(token)
    backend.deposit(caller.address, token, CREDIT)
    backend.lock(caller.address, token, int(time.time()) + 29 * 86_400)
    classes = tuple(sorted(set(data.types.values())))
    config = MarketConfig(
        settlement_address=to_hex(backend.address), backend="memory", allow_loopback_http=True, auto_approve=True,
        operator_callers=(to_hex(caller.address),),
    )  # fmt: skip
    work = Path(args.db).parent if args.db else Path(tempfile.mkdtemp(prefix="vw-measure-"))
    db_path = args.db or str(work / "measure.sqlite3")
    settings = Settings(db_path=db_path, task_classes=classes, mode="market", market=config)
    store = Store(settings.database, clock=clock)
    relayer = Relayer(
        settings=settings, market=market_settings(config), store=store,
        market_store=MarketStore(store.database, clock=clock), backend=backend, rng=random.Random(args.seed),
        clock=clock,
    )  # fmt: skip
    servers, nodes, accesses = [], {}, {}
    try:
        for model in (*LOW_COST, MIDDLE_MODEL, TRUSTED_MODEL):
            if args.dry_run:
                access_config: dict[str, Any] = {"kind": "recorded", "model": model}
            else:
                access_config = {
                    "kind": "mpp", "service": "openrouter", "model": MODEL_IDS[model], "intent": args.intent,
                    "max_tokens": args.max_tokens, "payer_key_env": args.payer_key_env, "root_account": args.root_account,
                    "limits": {"daily_cap": args.daily_cap_usd, "per_call_max": args.per_call_max_usd,
                               "session_deposit_cap": args.session_deposit_cap_usd},
                }  # fmt: skip
            access, start_nano, _ = build_access(access_config, env, ledger)
            role = "mid" if model == MIDDLE_MODEL else "trusted" if model == TRUSTED_MODEL else "low_cost"
            node = ProviderNode(
                signer=LocalSigner(os.urandom(32)), domain=backend.domain, token=token, task_classes=classes,
                roles=(role,), family=FAMILIES[model], access=access,
                bid=StandingBid(FEE_BPS, start_nano), clock=clock, outcome_source=backend.settled_event,
                funds_check=JobCheck(backend), limits=Limits(max_open_exposure=10**9, max_open_jobs=10**6),
            )  # fmt: skip
            server, thread, endpoint = serve_in_thread(create_provider_app(node))
            servers.append((server, thread))
            if role == "mid":
                backend.set_mid_provider(node.address)
            elif role == "trusted":
                backend.set_trusted_provider(node.address)
            relayer.register(node.registration(endpoint), kind="wrapped")
            nodes[model], accesses[model] = node, access

        results = []
        for index, task in enumerate(order):
            result = relayer.answer_custodial(
                caller, records[task].prompt, data.types[task], BUDGET, key_id=None, origin="operator"
            )
            results.append((task, result))
            if args.dry_run:
                clock.offset += 400
            if not args.quiet and (index + 1) % 20 == 0:
                spent = ledger.total if ledger else 0
                print(f"{index + 1}/{len(order)} jobs, upstream spend {spent / 1e6:.4f} USD", file=sys.stderr)
        clock.offset += 3_600
        relayer.flush()
        for node in nodes.values():
            node.refresh()

        jobs = len(results)
        correct = sum(r.answer_hash == to_hex(answer_hash(data.truth[task])) for task, r in results)
        providers = {}
        for model, node in nodes.items():
            revenue = backend.credit_of(token, node.address)
            providers[model] = {
                "role": "trusted" if model == TRUSTED_MODEL else "middle" if model == MIDDLE_MODEL else "low_cost",
                "upstream_calls": len(getattr(accesses[model], "payments", [])) or getattr(accesses[model], "calls", 0),
                "upstream_cost_usd": node.spent_nano / 1e9,
                "revenue_usd": revenue / 1e6,
                "profit_usd": revenue / 1e6 - node.spent_nano / 1e9,
                "final_bids_units": {c: node.bid.price(c) for c in classes},
                "payments": [
                    {"amount": p.amount, "reference": p.reference, "confirmed": p.confirmed, "intent": p.intent}
                    for p in getattr(accesses[model], "payments", [])
                ],
            }
        charged = sum(r.charged for _, r in results)
        return {
            "mode": "dry_run_recorded_answers" if args.dry_run else f"mpp_{args.intent}",
            "origin": "operator",
            "settlement": "in-memory mirror of the contract; no settlement transaction exists",
            "jobs": jobs,
            "status": {s: sum(r.status == s for _, r in results) for s in ("agreed", "resolved", "no_answer")},
            "decided_by": {d: sum(r.decided_by == d for _, r in results) for d in ("low_cost", "mid", "trusted", "nobody")},
            "accuracy": correct / jobs if jobs else None,
            "upstream_cost_per_job_usd": sum(node.spent_nano for node in nodes.values()) / 1e9 / max(jobs, 1),
            "caller_charged_per_job_usd": charged / 1e6 / max(jobs, 1),
            "relayer_fee_total_usd": backend.credit_of(token, treasury.address) / 1e6,
            "upstream_spend_total_usd": (ledger.total / 1e6) if ledger else 0.0,
            "providers": providers,
            "stats": relayer.db.stats()["all"],
            "database": db_path,
        }
    finally:
        relayer.close()
        for server, _ in servers:
            server.should_exit = True
        for _, thread in servers:
            thread.join(5)
        for access in accesses.values():
            close = getattr(access, "close", None)
            if close:
                close()


def main(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vw_service.measure", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="recorded answers; pays nothing")
    parser.add_argument("--confirm-spend", action="store_true", help="required for a run that pays")
    parser.add_argument("--daily-cap-usd", type=usd_units, help="most the five providers may pay in a day, together")
    parser.add_argument("--per-call-max-usd", type=usd_units, help="most one model call may cost")
    parser.add_argument("--session-deposit-cap-usd", type=usd_units, help="most a session may lock as deposit")
    parser.add_argument("--intent", choices=("charge", "session"), default="charge")
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--tasks", type=int, default=180)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--payer-key-env", default="TEMPO_PRIVATE_KEY", help="NAME of the variable holding the key")
    parser.add_argument("--root-account", default=None, help="the wallet address when the key is a Tempo access key")
    parser.add_argument("--db", default=None, help="SQLite file for this run's records (default: a temp directory)")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    if not args.dry_run:
        caps = (args.daily_cap_usd, args.per_call_max_usd, args.session_deposit_cap_usd)
        if not args.confirm_spend or any(cap is None for cap in caps):
            print(
                "refusing to start: a run that pays needs --confirm-spend and all of --daily-cap-usd, "
                "--per-call-max-usd and --session-deposit-cap-usd. Use --dry-run to pay nothing.",
                file=sys.stderr,
            )
            return 2
        estimate = worst_case(LOW_COST, args.max_tokens, args.intent, args.tasks)
        print(f"worst case for this run at the recorded quotes: {estimate['run_units'] / 1e6:.2f} USD "
              f"({estimate['per_job_units']} units per job); daily cap {args.daily_cap_usd / 1e6:.2f} USD", file=sys.stderr)  # fmt: skip
    try:
        report = run(args, env)
    except (ConfigError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=1)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    summary = {k: v for k, v in report.items() if k not in ("providers", "stats")}
    summary["provider_profit_usd"] = {m: round(p["profit_usd"], 6) for m, p in report["providers"].items()}
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
