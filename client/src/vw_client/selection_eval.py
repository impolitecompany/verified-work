"""Measure the pairing rules on the recorded model outputs, without hindsight.

    python -m vw_client.selection_eval [--calls PATH] [--seeds 20] [--json OUT]

Every number comes from real `run_job` calls on a `MemoryBackend` over the recorded answers of the
five low-cost models and the trusted model. Model cost is the recorded `usd` of each call a job
made. The task set is 180 synthetic tasks of three types, each type its own task class.

Experiments:
- online: the rule starts with no history and sees the tasks once, in a random order per seed.
- held out: statistics are learned on a random half of the tasks and frozen (no exploration, no
  further updates); the measurement is on the other half. "online train" learns by running the
  rule itself on the training half, so it only sees the pairs it chose. "full train" runs every
  pair on every training task, ten times the jobs a market would have paid for: an upper bound
  on what this much history can teach.
- references: the v0.1 rule (random pair of the top three), the best pair per type chosen with
  hindsight on all 180 tasks, the trusted model alone and the best single low-cost model alone.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backend import MemoryBackend
from .canonical import answer_hash, canonical, task_class_id
from .clock import ManualClock
from .job import run_job
from .model import JobState, ProviderRecord, all_in
from .provider import ScriptedProvider
from .ranking import select_pair
from .replay import (
    BUDGET,
    CHAIN_ID,
    CHEAP_PRICE,
    DEFAULT_CALLS,
    FEE_BPS,
    POOLS,
    TRUSTED_MODEL,
    TRUSTED_PRICE,
    Calls,
    best_pairs,
    load_calls,
    load_task_records,
    model_address,
)
from .selection import PairHistory, PairingPolicy, select_pair_by_agreement

POOL = POOLS[5]
MIDDLE_MODEL = "claude-haiku-5-5"  # the middle rung of the three-rung ladder
MIDDLE_PRICE = 30_000  # placeholder, between the low-cost and the trusted price; only model cost is measured
FAMILIES = {
    "openai-gpt-oss-120b": "openai",
    "openai-gpt-6-luna": "openai",
    "deepseek-v4-flash": "deepseek",
    "google-gemma-3-27b-it": "google",
    "mistral-small-3-2-24b-instruct": "mistral",
    MIDDLE_MODEL: "anthropic",
    TRUSTED_MODEL: "anthropic",
}
FROZEN = PairingPolicy(explore_bps=0, min_jobs=0)


@dataclass(frozen=True)
class Data:
    calls: Calls
    types: dict[int, str]
    truth: dict[int, str]

    @property
    def tasks(self) -> list[int]:
        return sorted(self.types)


@dataclass(frozen=True)
class Row:
    task: int
    pair: tuple[str, str]
    agreed: bool
    correct: bool
    cost_usd: float


def load(path: Path = DEFAULT_CALLS) -> Data | None:
    """None when the calls file or the task definitions next to it are missing."""
    if not path.exists():
        return None
    calls = load_calls(path, (*POOL, MIDDLE_MODEL, TRUSTED_MODEL))
    count = max((max(per_task, default=-1) for per_task in calls.answers.values()), default=-1) + 1
    records = load_task_records(path.resolve().parent.parent, count)
    if records is None:
        return None
    usable = [t for t in records if all(t in calls.answers[m] for m in calls.answers)]
    return Data(calls, {t: records[t].type for t in usable}, {t: records[t].answer for t in usable})


class Market:
    """A fresh MemoryBackend with replay prices, the recorded models as providers and one class per task type."""

    def __init__(
        self,
        data: Data,
        pool: Sequence[str] = POOL,
        per_type: bool = True,
        *,
        ladder: bool = False,
        cross_family: bool = False,
    ) -> None:
        self.data = data
        self.per_type = per_type
        self.ladder = ladder
        self.backend = MemoryBackend(
            model_address("treasury"), FEE_BPS, ManualClock(), chain_id=CHAIN_ID,
            evaluator_address=model_address("evaluator"),
        )  # fmt: skip
        self.caller = model_address("caller")
        self.has_middle = MIDDLE_MODEL in data.calls.answers
        if ladder and not self.has_middle:
            raise ValueError(f"the ladder needs recorded calls of {MIDDLE_MODEL}")
        middle = (MIDDLE_MODEL,) if self.has_middle else ()
        self.address = {model: model_address(model) for model in (*pool, *middle, TRUSTED_MODEL)}
        self.families = {self.address[m]: FAMILIES[m] for m in self.address} if cross_family else None
        self.name = {address: model for model, address in self.address.items()}
        self.providers = {
            address: ScriptedProvider({f"task:{t}": a for t, a in data.calls.answers[model].items()})
            for model, address in self.address.items()
        }
        labels = sorted(set(data.types.values())) if per_type else ["all"]
        self.classes = {label: task_class_id(f"replay:{label}") for label in labels}
        for model, address in self.address.items():
            for class_id in self.classes.values():
                price = {TRUSTED_MODEL: TRUSTED_PRICE, MIDDLE_MODEL: MIDDLE_PRICE}.get(model, CHEAP_PRICE)
                self.backend.set_price(address, class_id, price)
        self.history = PairHistory()

    def class_of(self, task: int) -> bytes:
        return self.classes[self.data.types[task] if self.per_type else "all"]

    def job(
        self,
        task: int,
        rng: random.Random,
        *,
        rule: str = "agreement",
        policy: PairingPolicy | None = None,
        forced: tuple[str, str] | None = None,
    ) -> Row:
        """One job. `forced` offers only that pair, so either rule can only pick it."""
        low_cost = forced or tuple(m for m in self.address if m not in (MIDDLE_MODEL, TRUSTED_MODEL))
        models = (*low_cost, TRUSTED_MODEL, *((MIDDLE_MODEL,) if self.ladder else ()))
        offered = {self.address[m]: self.providers[self.address[m]] for m in models}
        self.backend.mint(self.caller, BUDGET)
        result = run_job(
            self.backend, self.caller, f"task:{task}", self.class_of(task), BUDGET, offered,
            self.address[TRUSTED_MODEL], rng, history=self.history if rule == "agreement" else None, policy=policy,
            families=self.families if rule == "agreement" else None,
            middle_address=self.address[MIDDLE_MODEL] if self.ladder else None,  # the constructor checked it exists
        )  # fmt: skip
        return Row(
            task=task,
            pair=(self.name[result.provider_a], self.name[result.provider_b]),
            agreed=result.state is JobState.PASSED,
            correct=result.answer_hash == answer_hash(self.data.truth[task]),
            cost_usd=sum(self.data.calls.usd[self.name[call.provider]].get(task, 0.0) for call in result.calls),
        )

    def frozen_pair(self, task: int, rng: random.Random, rule: str, policy: PairingPolicy = FROZEN) -> tuple[str, str]:
        """The pair the rule would choose for this task from what this market has learned, changing nothing."""
        class_id = self.class_of(task)
        outside = tuple(self.address[m] for m in (TRUSTED_MODEL, MIDDLE_MODEL) if m in self.address)
        records: list[ProviderRecord] = self.backend.provider_records(class_id)
        trusted_cost = all_in(TRUSTED_PRICE, FEE_BPS)
        if rule == "agreement":
            first, second = select_pair_by_agreement(
                records, self.history, class_id, BUDGET, rng, FEE_BPS, trusted_cost=trusted_cost,
                max_total_cost=BUDGET - trusted_cost, exclude=outside, policy=policy, families=self.families,
            )  # fmt: skip
        else:
            first, second = select_pair(
                records, class_id, BUDGET, rng, FEE_BPS, max_total_cost=BUDGET - trusted_cost, exclude=outside
            )
        return self.name[first.address], self.name[second.address]


# ---- experiments ---------------------------------------------------------------------------


def online(
    data: Data,
    order: Sequence[int],
    seed: int,
    *,
    rule: str = "agreement",
    pool: Sequence[str] = POOL,
    per_type: bool = True,
    policy: PairingPolicy | None = None,
    ladder: bool = False,
    cross_family: bool = False,
) -> list[Row]:
    """Cold start, one pass over `order`, learning as it goes."""
    market = Market(data, pool, per_type, ladder=ladder, cross_family=cross_family)
    rng = random.Random(seed)
    return [market.job(task, rng, rule=rule, policy=policy) for task in order]


def held_out(
    data: Data,
    train: Sequence[int],
    test: Sequence[int],
    seed: int,
    *,
    rule: str = "agreement",
    full_train: bool = False,
    policy: PairingPolicy | None = None,
    ladder: bool = False,
    cross_family: bool = False,
) -> list[Row]:
    """Learn on `train`, freeze, measure on `test`. The measurement runs on a separate market."""
    learner = Market(data, ladder=ladder, cross_family=cross_family)
    rng = random.Random(seed)
    if full_train:
        pairs = [(a, b) for i, a in enumerate(POOL) for b in POOL[i + 1 :]]
        for task in train:
            for pair in pairs:
                learner.job(task, rng, rule=rule, forced=pair)
    else:
        for task in train:
            learner.job(task, rng, rule=rule, policy=policy)
    measure = Market(data, ladder=ladder)
    return [measure.job(task, rng, rule="spec", forced=learner.frozen_pair(task, rng, rule)) for task in test]


def hindsight(data: Data) -> tuple[list[Row], dict[str, tuple[str, str]]]:
    """Per type, the pair that agrees with the trusted model most often on all the tasks: chosen in-sample."""
    pairs = best_pairs(data.calls, POOL, data.types)
    market = Market(data)
    rng = random.Random(0)
    return [market.job(task, rng, rule="spec", forced=pairs[data.types[task]]) for task in data.tasks], pairs


def single(data: Data, model: str) -> list[Row]:
    """One model alone on every task; no job involved."""
    rows = []
    for task in data.tasks:
        answer = canonical(data.calls.answers[model].get(task, ""))
        correct = bool(answer) and answer == canonical(data.truth[task])
        rows.append(Row(task, (model, model), False, correct, data.calls.usd[model].get(task, 0.0)))
    return rows


# ---- summaries -----------------------------------------------------------------------------


def _mean_sd(values: Sequence[float]) -> dict[str, float]:
    return {"mean": statistics.fmean(values), "sd": statistics.pstdev(values) if len(values) > 1 else 0.0}


def summarise(runs: Sequence[Sequence[Row]]) -> dict[str, Any]:
    """Across runs: agreed share, correct share and model cost per job, each as mean and spread."""
    return {
        "runs": len(runs),
        "jobs_per_run": len(runs[0]),
        "agreed_share": _mean_sd([sum(r.agreed for r in rows) / len(rows) for rows in runs]),
        "correct_share": _mean_sd([sum(r.correct for r in rows) / len(rows) for rows in runs]),
        "cost_per_job_usd": _mean_sd([sum(r.cost_usd for r in rows) / len(rows) for rows in runs]),
    }


def thirds(runs: Sequence[Sequence[Row]]) -> list[dict[str, Any]]:
    """The learning curve: the same summary for the first, middle and last third of each run."""
    size = len(runs[0]) // 3
    return [summarise([rows[i * size : (i + 1) * size] for rows in runs]) for i in range(3)]


def evaluate(data: Data, seeds: int = 20) -> dict[str, Any]:
    tasks = data.tasks
    orders = []
    for seed in range(seeds):
        order = list(tasks)
        random.Random(f"order-{seed}").shuffle(order)
        orders.append(order)
    half = len(tasks) // 2
    splits = [(order[:half], order[half:]) for order in orders]

    results: dict[str, Any] = {"tasks": len(tasks), "seeds": seeds, "pool": list(POOL), "trusted": TRUSTED_MODEL}
    new = [online(data, order, seed) for seed, order in enumerate(orders)]
    old5 = [online(data, order, seed, rule="spec") for seed, order in enumerate(orders)]
    old3 = [online(data, order, seed, rule="spec", pool=POOLS[3], per_type=False) for seed, order in enumerate(orders)]
    results["online"] = {
        "agreement_rule": summarise(new) | {"thirds": thirds(new)},
        "v01_rule_pool5_per_type": summarise(old5) | {"thirds": thirds(old5)},
        "v01_rule_pool3_one_class": summarise(old3) | {"thirds": thirds(old3)},
    }

    variants = {
        "two_rungs": {},
        "two_rungs_cross_family": {"cross_family": True},
        "three_rungs": {"ladder": True},
        "three_rungs_cross_family": {"ladder": True, "cross_family": True},
    }
    if MIDDLE_MODEL not in data.calls.answers:
        variants = {name: options for name, options in variants.items() if not options.get("ladder")}
    results["ladder"] = {"middle": MIDDLE_MODEL, "families": FAMILIES, "cold_start": {}, "half_half": {}}
    for name, options in variants.items():
        rungs, family = options.get("ladder", False), options.get("cross_family", False)
        cold = (
            new
            if not options
            else [online(data, order, seed, ladder=rungs, cross_family=family) for seed, order in enumerate(orders)]
        )
        results["ladder"]["cold_start"][name] = summarise(cold)
        results["ladder"]["half_half"][name] = summarise(
            [
                held_out(data, train, test, seed, ladder=rungs, cross_family=family)
                for seed, (train, test) in enumerate(splits)
            ]
        )

    best_rows, pairs = hindsight(data)
    by_task = {row.task: row for row in best_rows}
    accuracy = {m: sum(r.correct for r in single(data, m)) for m in POOL}
    best_single = max(POOL, key=lambda m: accuracy[m])
    trusted_rows = {r.task: r for r in single(data, TRUSTED_MODEL)}
    single_rows = {r.task: r for r in single(data, best_single)}
    results["held_out"] = {
        "agreement_rule_online_train": summarise(
            [held_out(data, train, test, seed) for seed, (train, test) in enumerate(splits)]
        ),
        "agreement_rule_full_train": summarise(
            [held_out(data, train, test, seed, full_train=True) for seed, (train, test) in enumerate(splits)]
        ),
        "v01_rule_online_train": summarise(
            [held_out(data, train, test, seed, rule="spec") for seed, (train, test) in enumerate(splits)]
        ),
        "hindsight_best_pair": summarise([[by_task[t] for t in test] for _, test in splits]),
        "trusted_alone": summarise([[trusted_rows[t] for t in test] for _, test in splits]),
        "best_single_low_cost_alone": summarise([[single_rows[t] for t in test] for _, test in splits]),
    }
    results["references_all_tasks"] = {
        "hindsight_best_pair": summarise([best_rows]) | {"pairs": {k: list(v) for k, v in sorted(pairs.items())}},
        "trusted_alone": summarise([list(trusted_rows.values())]),
        "best_single_low_cost_alone": summarise([list(single_rows.values())]) | {"model": best_single},
    }
    return results


def _line(name: str, s: dict[str, Any]) -> str:
    cost, agreed, correct = s["cost_per_job_usd"], s["agreed_share"], s["correct_share"]
    return (
        f"{name:34s} cost/job {cost['mean']:.5f} (sd {cost['sd']:.5f})  agreed {agreed['mean']:6.1%} "
        f"(sd {agreed['sd']:.1%})  correct {correct['mean']:6.1%} (sd {correct['sd']:.1%})"
    )


def lines(results: dict[str, Any]) -> list[str]:
    out = [f"synthetic tasks, n = {results['tasks']}, {results['seeds']} seeds; model cost in USD per job"]
    out.append("online, cold start, one pass in random order:")
    for name, s in results["online"].items():
        out.append("  " + _line(name, s))
        for index, third in enumerate(s["thirds"]):
            out.append("    " + _line(f"third {index + 1}", third))
    out.append("held out: learned on a random half, frozen, measured on the other half:")
    out += ["  " + _line(name, s) for name, s in results["held_out"].items()]
    if "ladder" in results:
        ladder = results["ladder"]
        out.append(f"ladder (middle rung {ladder['middle']}) and the vendor-family rule, agreement pairing:")
        for label, key in (("cold start, one pass", "cold_start"), ("half/half, held out", "half_half")):
            out.append(f"  {label}:")
            out += ["    " + _line(name, s) for name, s in ladder[key].items()]
    out.append("references on all tasks:")
    out += ["  " + _line(name, s) for name, s in results["references_all_tasks"].items()]
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_client.selection_eval", description="Measure the pairing rules.")
    parser.add_argument("--calls", type=Path, default=DEFAULT_CALLS)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--json", type=Path, default=None, help="also write the results as JSON")
    args = parser.parse_args(argv)
    data = load(args.calls)
    if data is None:
        print(f"recorded calls or task definitions not found at {args.calls}")
        return 1
    results = evaluate(data, args.seeds)
    print("\n".join(lines(results)))
    if args.json is not None:
        args.json.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
