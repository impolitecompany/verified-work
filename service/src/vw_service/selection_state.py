"""The shared statistics that provider selection reads, built so that no one caller can steer them.

What trains them: `/v1/answers` jobs that were charged and ended agreed or resolved, from keys that
are still active. Trial traffic and evaluations (keyed or not) are selected for from these
statistics but never add to them. Each key's contribution is kept on its own rows in the database,
one per UTC day, so the limits below are exact and the state survives a restart:

- evidence older than `train_window_days` no longer counts (a rolling window) and is deleted;
- a key's jobs stop counting once it has contributed `train_jobs_per_key_per_class_per_day` jobs to a
  task class in a UTC day, or `train_jobs_per_key_per_class_per_window` within the window (both
  enforced when the job is recorded, in `Store.train_record`);
- when the evidence for a pair (or a provider) comes from at least `train_share_min_keys` keys, each
  key's part is cut down until no key supplies more than `train_key_share_bps` of the total;
- with fewer keys than that, each key's part is cut to `train_few_keys_jobs_per_key` jobs.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from vw_client import PairHistory, PairRecord

from .config import Settings
from .store import Store

BPS = 10_000


def capped_total(
    contributions: Sequence[tuple[int, int]], share_bps: int, min_keys: int, few_keys_cap: int
) -> tuple[int, int]:
    """Combine per-key (jobs, successes) into one (jobs, successes) under the per-key limits.

    With fewer than `min_keys` contributing keys, each key counts for at most `few_keys_cap` jobs.
    Otherwise every key's jobs are cut to the largest whole number `c` for which
    `c <= share * sum(min(jobs_k, c))`, so no key holds more than the share of what is counted.
    Either way a key's successes are scaled in proportion (rounded to the nearest whole job).
    """
    rows = [(jobs, wins) for jobs, wins in contributions if jobs > 0]
    if len(rows) < min_keys:
        cap = few_keys_cap
    else:

        def fits(cap: int) -> bool:
            return cap * BPS <= share_bps * sum(min(jobs, cap) for jobs, _ in rows)

        cap, high = 0, max(jobs for jobs, _ in rows)  # fits(0) holds; the caps that fit form a range from 0
        while cap < high:
            middle = (cap + high + 1) // 2
            if fits(middle):
                cap = middle
            else:
                high = middle - 1
    total_jobs = total_wins = 0
    for jobs, wins in rows:
        counted = min(jobs, cap)
        total_jobs += counted
        total_wins += (wins * counted + jobs // 2) // jobs
    return total_jobs, total_wins


def shared_state(
    store: Store, settings: Settings, task_class: str, class_id: bytes, addresses: Mapping[str, bytes]
) -> tuple[PairHistory, dict[bytes, tuple[int, int]]]:
    """(pair history, provider jobs and passes) for one task class, from every key's rows, capped."""
    pair_rows, provider_rows = store.train_rows(task_class, settings.train_window_days)
    limits = (settings.train_key_share_bps, settings.train_share_min_keys, settings.train_few_keys_jobs_per_key)
    pairs: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for _, first, second, jobs, agreed in pair_rows:
        pairs[(first, second)].append((jobs, agreed))
    records = []
    for (first, second), contributions in sorted(pairs.items()):
        if first in addresses and second in addresses:
            jobs, agreed = capped_total(contributions, *limits)
            a, b = sorted((addresses[first], addresses[second]))
            records.append(PairRecord(class_id, a, b, jobs, agreed))
    providers: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for _, provider, jobs, passes in provider_rows:
        providers[provider].append((jobs, passes))
    reputation = {
        addresses[provider]: capped_total(contributions, *limits)
        for provider, contributions in providers.items()
        if provider in addresses
    }
    return PairHistory(records), reputation
