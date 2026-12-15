"""Replay recorded model outputs through run_job on the MemoryBackend.

    python -m vw_client.replay [--calls PATH] [--seed N] [--mode ranked|best-pair] [--pool 3|5]

`ranked` (default) is the SPEC section 5 policy: one task class, top 3 by score, random pair.
`best-pair` gives every task type its own class and always pairs the two cheap models that agree
most often with the trusted model on that type. It needs the task types (and uses the ground-truth
answers) from the agent-economy repo that holds the calls file; without them it is skipped.
Both files are only read. Prices are replay constants, not real prices.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import random
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .backend import LocalBackend, MemoryBackend
from .canonical import answer_hash, canonical, keccak256, task_class_id
from .clock import ManualClock
from .job import run_job
from .model import Address, JobState
from .provider import ScriptedProvider, extract_answer

# The recorded model calls live in the public experiment repo (github.com/koko1123/agent-economy).
# Point AGENT_ECONOMY_DIR at a checkout; the default assumes it sits beside this repository.
_SIBLING = Path(__file__).resolve().parents[4] / "agent-economy"
DEFAULT_CALLS = Path(os.environ.get("AGENT_ECONOMY_DIR", _SIBLING)) / "real" / "calls.jsonl"
TRUSTED_MODEL = "claude-sonnet-5-5"
POOLS: dict[int, tuple[str, ...]] = {
    3: ("openai-gpt-oss-120b", "openai-gpt-6-luna", "google-gemma-3-27b-it"),
    5: (
        "openai-gpt-oss-120b",
        "openai-gpt-6-luna",
        "deepseek-v4-flash",
        "google-gemma-3-27b-it",
        "mistral-small-3-2-24b-instruct",
    ),
}
CHEAP_PRICE = 10_000  # 0.01 in 6-decimal units
TRUSTED_PRICE = 100_000
BUDGET = 150_000
FEE_BPS = 250
CHAIN_ID = 31337
OUTCOMES = {JobState.PASSED: "agreed", JobState.RESOLVED: "resolved", JobState.REFUNDED: "refunded"}


class TaskTypesUnavailable(Exception):
    """best-pair mode needs agent_economy.real.tasks next to the calls file."""


@dataclass(frozen=True)
class Calls:
    answers: dict[str, dict[int, str]]  # model -> task -> extracted answer ("" when there is none)
    usd: dict[str, dict[int, float]]  # model -> task -> real cost of that solve call


@dataclass(frozen=True)
class JobRow:
    job_id: int
    task: int
    task_type: str | None
    task_class: bytes
    pair: tuple[str, str]
    outcome: str  # agreed | resolved | refunded
    answer_hash: bytes | None
    correct: bool | None  # final answer equals the ground truth; None when unknown or no answer
    charges: dict[str, int]
    receipts: dict[str, int]
    fee: int
    refund: int
    model_cost_usd: float  # real cost of the solve calls this job used


@dataclass(frozen=True)
class ProviderRow:
    model: str
    address: Address
    task_class: bytes
    label: str
    jobs: int
    passes: int
    price: int


@dataclass
class ReplayRun:
    mode: str
    seed: int
    pool: tuple[str, ...]
    rows: list[JobRow] = field(default_factory=list)
    providers: list[ProviderRow] = field(default_factory=list)
    earned: dict[str, int] = field(default_factory=dict)
    best_pairs: dict[str, tuple[str, str]] = field(default_factory=dict)
    trusted_only_usd: float = 0.0

    def count(self, outcome: str) -> int:
        return sum(row.outcome == outcome for row in self.rows)

    def lines(self) -> list[str]:
        jobs = len(self.rows) or 1
        agreed, resolved, refunded = (self.count(o) for o in ("agreed", "resolved", "refunded"))
        charged = sum(sum(row.charges.values()) for row in self.rows)
        received = sum(sum(row.receipts.values()) for row in self.rows)
        fees, refunds = sum(row.fee for row in self.rows), sum(row.refund for row in self.rows)
        market = sum(row.model_cost_usd for row in self.rows)
        out = [
            f"jobs: {len(self.rows)}",
            f"passed by agreement: {agreed} ({agreed / jobs:.1%})",
            f"escalated: {resolved + refunded} ({(resolved + refunded) / jobs:.1%})",
            f"  resolved by trusted: {resolved} ({resolved / jobs:.1%})",
            f"no answer (refunded): {refunded} ({refunded / jobs:.1%})",
            f"budget {BUDGET * len(self.rows)} = caller charges {charged} + refunds {refunds}",
            f"caller charges {charged} = provider receipts {received} + treasury fees {fees}",
            f"model cost usd: market {market:.4f}, trusted on every task {self.trusted_only_usd:.4f}",
        ]
        graded = [row for row in self.rows if row.correct is not None]
        if graded:
            wrong_agreed = sum(row.outcome == "agreed" and not row.correct for row in graded)
            out.append(f"final answer correct: {sum(bool(row.correct) for row in graded)} of {len(graded)}")
            out.append(f"agreed on a wrong answer: {wrong_agreed}")
        out += [f"best pair for {kind}: {' + '.join(pair)}" for kind, pair in sorted(self.best_pairs.items())]
        pairs = Counter(" + ".join(sorted(row.pair)) for row in self.rows)
        out += [f"pair {name}: {count}" for name, count in sorted(pairs.items())]
        out += [f"record {p.model} [{p.label}]: jobs={p.jobs} passes={p.passes}" for p in self.providers if p.jobs]
        return out


def model_address(model: str) -> Address:
    return keccak256(model.encode("utf-8"))[-20:]


def load_calls(path: Path, models: tuple[str, ...]) -> Calls:
    """Solve rows only. The recorded prompts asked for an ANSWER: line, so a row without one has no answer."""
    answers: dict[str, dict[int, str]] = {model: {} for model in models}
    usd: dict[str, dict[int, float]] = {model: {} for model in models}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            model = row.get("agent")
            if row.get("kind") != "solve" or model not in answers:
                continue
            content = "" if row.get("error") else (row.get("content") or "")
            answers[model][int(row["task"])] = extract_answer(content, require_marker=True)
            usd[model][int(row["task"])] = float(row.get("usd") or 0.0)
    return Calls(answers, usd)


@dataclass(frozen=True)
class TaskRecord:
    type: str
    prompt: str
    answer: str  # ground truth


def load_task_records(repo: Path, count: int) -> dict[int, TaskRecord] | None:
    """task id -> type, prompt text and ground-truth answer from agent_economy.real.tasks, or None.

    Imports that module from the checkout (so it runs its code) and writes nothing there.
    """
    if not (repo / "agent_economy" / "real" / "tasks.py").exists():
        return None
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # read-only repo: no __pycache__ writes
    sys.path.insert(0, str(repo))
    try:
        tasks = importlib.import_module("agent_economy.real.tasks").make_tasks(count)
        return {i: TaskRecord(str(task.type), str(task.prompt), str(task.answer)) for i, task in enumerate(tasks)}
    except Exception:  # noqa: BLE001 - any failure just disables the optional mode
        return None
    finally:
        sys.path.remove(str(repo))
        sys.dont_write_bytecode = saved


def load_tasks(repo: Path, count: int) -> dict[int, tuple[str, str]] | None:
    """task id -> (type, ground-truth answer), or None. Kept for callers that do not need the prompt."""
    records = load_task_records(repo, count)
    return None if records is None else {index: (task.type, task.answer) for index, task in records.items()}


def best_pairs(calls: Calls, pool: tuple[str, ...], types: dict[int, str]) -> dict[str, tuple[str, str]]:
    """Per task type, the two pool models whose canonical answer most often equals the trusted one."""
    result: dict[str, tuple[str, str]] = {}
    for kind in sorted(set(types.values())):
        tasks = [t for t, k in types.items() if k == kind]
        trusted = {t: canonical(calls.answers[TRUSTED_MODEL].get(t, "")) for t in tasks}
        hits = {m: sum(bool(trusted[t]) and canonical(calls.answers[m].get(t, "")) == trusted[t] for t in tasks)
                for m in pool}  # fmt: skip
        first, second = sorted(pool, key=lambda m: -hits[m])[:2]  # stable: pool order breaks ties
        result[kind] = (first, second)
    return result


def run_replay(
    path: Path = DEFAULT_CALLS,
    seed: int = 0,
    mode: str = "ranked",
    pool: tuple[str, ...] = POOLS[3],
    *,
    backend: LocalBackend | None = None,
    addresses: dict[str, Address] | None = None,
    limit: int | None = None,
) -> ReplayRun:
    """With no `backend`, a fresh MemoryBackend. Otherwise any LocalBackend (ChainBackend on Anvil), with
    `addresses` naming its accounts for "caller" and for every model. `limit` keeps the first N tasks."""
    if mode not in ("ranked", "best-pair"):
        raise ValueError(f"unknown mode {mode!r}")
    calls = load_calls(path, (*pool, TRUSTED_MODEL))
    task_ids = sorted(set().union(*(calls.answers[m].keys() for m in calls.answers)))
    tasks = load_tasks(path.resolve().parent.parent, max(task_ids, default=-1) + 1)
    if mode == "best-pair" and tasks is None:
        raise TaskTypesUnavailable(f"agent_economy.real.tasks not importable next to {path}")
    types = {t: tasks[t][0] for t in task_ids} if tasks else {}
    run = ReplayRun(mode, seed, pool)
    if mode == "best-pair":
        run.best_pairs = best_pairs(calls, pool, types)
    labels = sorted(set(types.values())) if mode == "best-pair" else ["all"]
    classes = {label: task_class_id(f"replay:{label}") for label in labels}

    task_ids = task_ids[:limit] if limit is not None else task_ids
    book = addresses or {name: model_address(name) for name in ("caller", *pool, TRUSTED_MODEL)}
    caller, trusted = book["caller"], book[TRUSTED_MODEL]
    if backend is None:
        backend = MemoryBackend(
            model_address("treasury"), FEE_BPS, ManualClock(), chain_id=CHAIN_ID,
            evaluator_address=model_address("evaluator"),
        )  # fmt: skip
    backend.mint(caller, BUDGET * len(task_ids))
    names = {book[model]: model for model in (*pool, TRUSTED_MODEL)}
    before = {address: backend.balance_of(address) for address in names}
    providers = {
        address: ScriptedProvider({f"task:{t}": a for t, a in calls.answers[model].items()})
        for address, model in names.items()
    }
    for address, model in names.items():
        for task_class in classes.values():
            backend.set_price(address, task_class, TRUSTED_PRICE if model == TRUSTED_MODEL else CHEAP_PRICE)

    rng = random.Random(seed)
    for task in task_ids:
        label = types[task] if mode == "best-pair" else "all"
        allowed = (*run.best_pairs[label], TRUSTED_MODEL) if mode == "best-pair" else tuple(names.values())
        offered = {address: providers[address] for address, model in names.items() if model in allowed}
        result = run_job(backend, caller, f"task:{task}", classes[label], BUDGET, offered, trusted, rng)
        pair = (names[result.provider_a], names[result.provider_b])
        used = (*pair, TRUSTED_MODEL) if result.escalated else pair
        correct = None
        if tasks and result.answer_hash is not None:
            correct = result.answer_hash == answer_hash(tasks[task][1])
        row = JobRow(
            job_id=result.job_id, task=task, task_type=types.get(task), task_class=classes[label], pair=pair,
            outcome=OUTCOMES[result.state], answer_hash=result.answer_hash, correct=correct,
            charges={names[a]: v for a, v in result.charges.items()},
            receipts={names[a]: v for a, v in result.payments.items()},
            fee=result.fee, refund=result.refund,
            model_cost_usd=sum(calls.usd[m].get(task, 0.0) for m in used),
        )  # fmt: skip
        run.rows.append(row)
    for label, task_class in classes.items():
        for record in backend.provider_records(task_class):
            model = names[record.address]
            run.providers.append(
                ProviderRow(model, record.address, task_class, label, record.jobs, record.passes, record.price)
            )
    run.earned = {model: backend.balance_of(address) - before[address] for address, model in names.items()}
    run.trusted_only_usd = sum(calls.usd[TRUSTED_MODEL].get(t, 0.0) for t in task_ids)
    if isinstance(backend, MemoryBackend):
        assert backend.escrow == 0
    return run


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="vw_client.replay", description="Replay recorded model outputs.")
    parser.add_argument("--calls", type=Path, default=DEFAULT_CALLS)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--mode", choices=("ranked", "best-pair"), default="ranked")
    parser.add_argument("--pool", type=int, choices=sorted(POOLS), default=None, help="cheap model pool size")
    args = parser.parse_args(argv)
    if args.pool is None:
        args.pool = 5 if args.mode == "best-pair" else 3
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if not args.calls.exists():
        print(f"calls file not found: {args.calls}")
        return 1
    print(f"replay of {args.calls} (mode {args.mode}, pool {args.pool}, seed {args.seed})")
    try:
        run = run_replay(args.calls, args.seed, args.mode, POOLS[args.pool])
    except TaskTypesUnavailable as error:
        print(f"skipped: {error}")
        return 0
    print("\n".join(run.lines()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
