"""The shared statistics that provider selection reads, built so that no one caller can steer them.

What trains them: billed `/v1/answers` jobs only. Trial traffic and evaluations (keyed or not) are
selected for from these statistics but never add to them. Each key's contribution is kept on its
own row in SQLite, so the limits below are exact and the state survives a restart:

- a key's jobs stop counting once it has contributed `train_jobs_per_key_per_class_per_day` jobs to a
  task class in a UTC day (enforced when the job is recorded, in `Store.train_record`);
- when the evidence for a pair (or a provider) comes from at least `train_share_min_keys` keys, each
  key's part is cut down until no key supplies more than `train_key_share_bps` of the total.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from vw_client import PairHistory, PairRecord

from .config import Settings
from .store import Store

BPS = 10_000


def capped_total(contributions: Sequence[tuple[int, int]], share_bps: int, min_keys: int) -> tuple[int, int]:
    """Combine per-key (jobs, successes) into one (jobs, successes) under the share cap.

    With fewer than `min_keys` contributing keys the plain sums are returned. Otherwise every key's
    jobs are cut to the largest whole number `c` for which `c <= share * sum(min(jobs_k, c))`, so no
    key holds more than the share of what is counted, and its successes are scaled in proportion
    (rounded to the nearest whole job).
    """
    rows = [(jobs, wins) for jobs, wins in contributions if jobs > 0]
    if len(rows) < min_keys:
        return sum(jobs for jobs, _ in rows), sum(wins for _, wins in rows)

    def fits(cap: int) -> bool:
        return cap * BPS <= share_bps * sum(min(jobs, cap) for jobs, _ in rows)

    low, high = 0, max(jobs for jobs, _ in rows)  # fits(0) holds; the caps that fit form a range from 0
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    total_jobs = total_wins = 0
    for jobs, wins in rows:
        counted = min(jobs, low)
        total_jobs += counted
        total_wins += (wins * counted + jobs // 2) // jobs
    return total_jobs, total_wins


def shared_state(
    store: Store, settings: Settings, task_class: str, class_id: bytes, addresses: Mapping[str, bytes]
) -> tuple[PairHistory, dict[bytes, tuple[int, int]]]:
    """(pair history, provider jobs and passes) for one task class, from every key's rows, capped."""
    pair_rows, provider_rows = store.train_rows(task_class)
    share, min_keys = settings.train_key_share_bps, settings.train_share_min_keys
    pairs: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for first, second, jobs, agreed in pair_rows:
        pairs[(first, second)].append((jobs, agreed))
    records = []
    for (first, second), contributions in sorted(pairs.items()):
        if first in addresses and second in addresses:
            jobs, agreed = capped_total(contributions, share, min_keys)
            a, b = sorted((addresses[first], addresses[second]))
            records.append(PairRecord(class_id, a, b, jobs, agreed))
    providers: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for provider, jobs, passes in provider_rows:
        providers[provider].append((jobs, passes))
    reputation = {
        addresses[provider]: capped_total(contributions, share, min_keys)
        for provider, contributions in providers.items()
        if provider in addresses
    }
    return PairHistory(records), reputation
