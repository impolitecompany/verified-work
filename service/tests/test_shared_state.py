"""Selection statistics cannot be steered by unkeyed traffic, by evaluations, or far by any one key."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from conftest import FakeProviders, MakeService, Service
from vw_client import PairingPolicy
from vw_client.canonical import task_class_id
from vw_client.replay import model_address
from vw_client.selection import expected_agreement

from vw_service.config import ConfigError, Settings
from vw_service.providers import ModelAnswer, SpendCapExceeded, Task
from vw_service.selection_state import capped_total, shared_state
from vw_service.store import Store

MODELS = ("low-a", "low-b", "low-c")
ADDRESSES = {model: model_address(model) for model in MODELS}
CLASS_ID = task_class_id("vw-service:default")
BOTH_PASSED, BOTH_FAILED = [("low-a", True), ("low-b", True)], [("low-a", False), ("low-b", False)]
LIMITS = {"daily_cap": 200, "window_cap": 1_000, "window_days": 30}
DAY = 86_400


class Clock:
    """A settable clock for the store, so tests can move across days."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.time = start

    def __call__(self) -> float:
        return self.time


def three_providers(count: int = 60) -> FakeProviders:
    """low-a and low-b always agree on the right answer; low-c is always wrong."""
    providers = FakeProviders(low_cost_models=MODELS)
    for index in range(count):
        providers.script(f"q{index}", "right", "right", trusted="right")
        providers.answers.setdefault("low-c", {})[f"q{index}"] = f"wrong-{index}"
    return providers


def state(service: Service) -> tuple[list, dict]:  # type: ignore[type-arg]
    history, reputation = shared_state(service.store, service.settings, "default", CLASS_ID, ADDRESSES)
    return history.records(), reputation


def fast(**overrides: object) -> dict[str, object]:
    return {"rate_per_ip_per_minute": 100_000, "rate_per_key_per_minute": 100_000, "pair_explore_bps": 1} | overrides


def test_trial_traffic_never_changes_the_shared_statistics(make_service: MakeService) -> None:
    providers = three_providers()
    service = make_service(providers, **fast(trial_runs_per_ip_per_month=10_000, trial_daily_spend_cap_nano=10**15))
    _, _, auth = service.new_key(100_000_000)
    for index in range(12):  # some honest keyed history to protect
        assert service.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth).status_code == 200
    dump, before = service.store.train_dump(), state(service)
    assert dump and before[0]

    # Adversarial prompts: the good pair is made to disagree, and the weak provider to agree with one of them.
    for index in range(300):
        prompt = f"poison-{index}"
        providers.answers["low-a"][prompt], providers.answers["low-b"][prompt] = "x", "y"
        providers.answers["low-c"][prompt], providers.answers["trusted"][prompt] = "x", "x"
        assert service.client.post("/v1/try", json={"prompt": prompt}).status_code == 200
    poison = [{"prompt": f"poison-{i}", "expected": "x"} for i in range(5)]
    for _ in range(10):
        created = service.client.post("/v1/evaluations", json=poison)
        assert service.client.get(created.json()["status_url"]).json()["summary"]["evaluated"] == 5
    assert service.store.train_dump() == dump  # byte for byte: 350 unkeyed jobs wrote nothing
    assert state(service) == before
    # They were still selected for from the shared statistics: low-c, known to be bad, was left out.
    asked = {model for model, prompt in providers.calls if prompt.startswith("poison-")}
    assert asked == {"low-a", "low-b", "trusted"}


def test_evaluations_do_not_train_even_with_a_key(make_service: MakeService) -> None:
    providers = three_providers()
    service = make_service(providers, **fast())
    key_id, _, auth = service.new_key(100_000_000)
    items = [{"prompt": f"q{index}", "expected": "right"} for index in range(40)]
    created = service.client.post("/v1/evaluations", json=items, headers=auth)
    result = service.client.get(created.json()["status_url"], headers=auth).json()
    assert result["summary"]["evaluated"] == 40 and result["summary"]["pipeline"]["charged"] > 0  # served and billed
    assert service.store.train_dump() == [] and state(service) == ([], {})
    # A plain answer from the same key does train.
    assert service.client.post("/v1/answers", json={"prompt": "q0"}, headers=auth).status_code == 200
    records, reputation = state(service)
    assert sum(record.jobs for record in records) == 1 and len(reputation) == 2
    assert ("evidence_days", key_id, "default", service.store.day_number(), 1) in service.store.train_dump()


def test_capped_total_limits_any_one_key_to_its_share() -> None:
    # Below four contributing keys the share rule cannot work, so each key counts for at most 50 jobs.
    assert capped_total([(10_000, 0), (10, 10), (10, 10)], 2_500, 4, 50) == (70, 20)
    assert capped_total([(10_000, 2_500)], 2_500, 4, 50) == (50, 13)  # one key alone: 50 jobs, successes scaled
    assert capped_total([], 2_500, 4, 50) == (0, 0) and capped_total([(0, 0), (7, 3)], 2_500, 4, 50) == (7, 3)
    assert capped_total([(60, 60), (40, 0)], 2_500, 4, 0) == (0, 0)  # a cap of 0: nothing counts until four keys do
    # With four keys at a 25% share, everyone is cut to the smallest contribution.
    assert capped_total([(10_000, 0), (10, 10), (10, 10), (10, 10)], 2_500, 4, 50) == (40, 30)
    # Five keys: the cap c solves c <= 0.25 * sum(min(jobs, c)); here c = 30, and successes scale with it.
    rows = [(1_000, 500), (30, 30), (30, 0), (20, 20), (10, 5)]
    assert capped_total(rows, 2_500, 4, 50) == (120, 15 + 30 + 0 + 20 + 5)
    # Nobody over the share: nothing is cut.
    assert capped_total([(10, 1), (10, 2), (10, 3), (10, 4), (10, 5)], 2_500, 4, 50) == (50, 15)
    rng = random.Random(4)
    for _ in range(300):
        rows = [(rng.choice((0, 1, 5, 50, 5_000)), 0) for _ in range(rng.randint(4, 9))]
        rows = [(jobs, rng.randint(0, jobs)) for jobs, _ in rows]
        total, wins = capped_total(rows, 2_500, 4, 50)
        live = [jobs for jobs, _ in rows if jobs]
        if len(live) >= 4:
            cap = max(c for c in range(max(live) + 1) if 4 * c <= sum(min(j, c) for j in live))  # brute force
            assert total == sum(min(j, cap) for j in live) and 4 * min(max(live), cap) <= total
        else:
            assert total == sum(min(j, 50) for j in live)
        assert 0 <= wins <= total


def test_one_key_flooding_ten_thousand_jobs_stays_within_its_bounds(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "flood.sqlite3"))
    store = Store(settings.db_path)
    honest = [store.create_key(f"honest-{i}")[0] for i in range(3)]
    attacker = store.create_key("attacker")[0]
    for key_id in honest:  # 50 jobs each in which low-a and low-b agreed and passed
        for _ in range(50):
            assert store.train_record(key_id, "default", ("low-a", "low-b"), True, BOTH_PASSED, **LIMITS)
    counted = 0
    for _ in range(10_000):  # the attacker reports the pair disagreeing and both failing, ten thousand times
        counted += store.train_record(attacker, "default", ("low-b", "low-a"), False, BOTH_FAILED, **LIMITS)
    assert counted == 200  # the daily count cap: 9800 jobs did not count at all

    history, reputation = shared_state(store, settings, "default", CLASS_ID, ADDRESSES)
    pair = history.get(CLASS_ID, ADDRESSES["low-a"], ADDRESSES["low-b"])
    # Four keys contributed, so the attacker's 200 are cut to a quarter of the evidence: 50 of 200.
    assert (pair.jobs, pair.agreed) == (200, 150)
    assert reputation[ADDRESSES["low-a"]] == (200, 150) == reputation[ADDRESSES["low-b"]]
    assert pair.agreed / pair.jobs >= 1 - settings.train_key_share_bps / 10_000
    # The estimate the rule uses stays well above what unbounded counting would give (150 of 10150, under 2%).
    from vw_client.model import ProviderRecord

    a = ProviderRecord(ADDRESSES["low-a"], CLASS_ID, *reputation[ADDRESSES["low-a"]], price=1)
    b = ProviderRecord(ADDRESSES["low-b"], CLASS_ID, *reputation[ADDRESSES["low-b"]], price=1)
    assert float(expected_agreement(pair, a, b, PairingPolicy().prior_weight)) > 0.73

    # With only one honest key beside the attacker the share rule cannot apply. It does not fail open:
    # each key then counts for at most 50 jobs, however many it recorded.
    lone = Store(str(tmp_path / "lone.sqlite3"))
    good, bad = lone.create_key("good")[0], lone.create_key("bad")[0]
    for _ in range(120):
        lone.train_record(good, "default", ("low-a", "low-b"), True, BOTH_PASSED, **LIMITS)
    assert (
        sum(lone.train_record(bad, "default", ("low-a", "low-b"), False, BOTH_FAILED, **LIMITS) for _ in range(1_000))
        == 200
    )
    history, reputation = shared_state(lone, settings, "default", CLASS_ID, ADDRESSES)
    alone = history.get(CLASS_ID, ADDRESSES["low-a"], ADDRESSES["low-b"])
    assert (alone.jobs, alone.agreed) == (100, 50) and reputation[ADDRESSES["low-a"]] == (100, 50)
    # And a key entirely alone moves a pair by 50 jobs at most.
    solo = Store(str(tmp_path / "solo.sqlite3"))
    only = solo.create_key("only")[0]
    for _ in range(200):
        solo.train_record(only, "default", ("low-a", "low-b"), False, BOTH_FAILED, **LIMITS)
    history, reputation = shared_state(solo, settings, "default", CLASS_ID, ADDRESSES)
    assert history.get(CLASS_ID, ADDRESSES["low-a"], ADDRESSES["low-b"]).jobs == 50
    assert reputation[ADDRESSES["low-b"]] == (50, 0)


def test_a_key_past_its_daily_training_cap_is_still_served_and_billed(make_service: MakeService) -> None:
    service = make_service(three_providers(), **fast(train_jobs_per_key_per_class_per_day=5))
    key_id, _, auth = service.new_key(100_000_000)
    for index in range(30):
        body = service.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth).json()
        assert body["answer"] == "right" and body["charged"] > 0
    records, reputation = state(service)
    assert sum(record.jobs for record in records) == 5  # 25 jobs served but not counted
    assert sum(jobs for jobs, _ in reputation.values()) == 10
    debits = [entry for entry in service.store.ledger_entries(key_id) if entry[0] == "debit"]
    assert len(debits) == 30
    # The cap is per task class: the same key can still train another class today.
    assert (
        service.client.post("/v1/answers", json={"prompt": "q0", "task_class": "arith"}, headers=auth).status_code
        == 200
    )
    assert ("evidence_days", key_id, "arith", service.store.day_number(), 1) in service.store.train_dump()


def test_selection_state_survives_a_restart(make_service: MakeService) -> None:
    providers = three_providers()
    first = make_service(providers, **fast())
    _, _, auth = first.new_key(100_000_000)
    for index in range(20):
        first.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth)
    learned = state(first)
    assert learned[1][ADDRESSES["low-c"]][0] >= 3 and learned[1][ADDRESSES["low-c"]][1] == 0

    # A new process on the same database: new app, new in-memory backend, same statistics.
    restarted_providers = three_providers()
    restarted = make_service(restarted_providers, **fast())
    assert restarted.client.app.state.pipeline.backend is not first.client.app.state.pipeline.backend  # type: ignore[attr-defined]
    assert state(restarted) == learned
    for index in range(20, 40):
        body = restarted.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth).json()
        assert body["status"] == "agreed"  # no cold start: the provider known to be wrong is not tried again
    assert "low-c" not in {model for model, _ in restarted_providers.calls}


def test_agreement_pairing_refuses_to_start_without_exploration() -> None:
    with pytest.raises(ConfigError, match="VW_PAIR_EXPLORE_BPS"):
        Settings(pair_explore_bps=0)
    with pytest.raises(ConfigError, match="VW_PAIR_EXPLORE_BPS"):
        Settings.from_env({"VW_PAIR_EXPLORE_BPS": "0"})
    assert Settings.from_env({}).pair_explore_bps == 500
    assert (
        Settings.from_env({"VW_PAIRING": "spec", "VW_PAIR_EXPLORE_BPS": "0"}).pairing == "spec"
    )  # no estimate to poison
    with pytest.raises(ConfigError):
        Settings(train_key_share_bps=2_000, train_share_min_keys=4)  # four keys at 20% each could never add up
    defaults = Settings.from_env({})
    assert (
        defaults.train_jobs_per_key_per_class_per_day,
        defaults.train_key_share_bps,
        defaults.train_share_min_keys,
        defaults.train_window_days,
        defaults.train_jobs_per_key_per_class_per_window,
        defaults.train_few_keys_jobs_per_key,
    ) == (200, 2_500, 4, 30, 1_000, 50)
    with pytest.raises(ConfigError):
        Settings(train_window_days=0)


def test_a_patient_key_cannot_accumulate_and_old_evidence_expires(tmp_path: Path) -> None:
    clock = Clock()
    settings = Settings(db_path=str(tmp_path / "patient.sqlite3"))
    store = Store(settings.db_path, clock)
    key_id = store.create_key("patient")[0]
    counted_per_day = []
    for _ in range(12):  # twelve days at full speed: 300 attempts a day against a cap of 200 a day
        counted_per_day.append(
            sum(
                store.train_record(key_id, "default", ("low-a", "low-b"), False, BOTH_FAILED, **LIMITS)
                for _ in range(300)
            )
        )
        clock.time += DAY
    # Five full days, then the cap for the whole window (1000) is reached and nothing more counts.
    assert counted_per_day == [200] * 5 + [0] * 7
    history, _ = shared_state(store, settings, "default", CLASS_ID, ADDRESSES)
    # Read back, the lone key still moves the pair by 50 jobs, not by 1000.
    assert history.get(CLASS_ID, ADDRESSES["low-a"], ADDRESSES["low-b"]).jobs == 50
    # The cap is per task class: another class is untouched.
    assert store.train_record(key_id, "arith", ("low-a", "low-b"), True, BOTH_PASSED, **LIMITS)

    # Day 30 after the first job: the first day's 200 jobs have left the window, so 200 may count again.
    clock.time = 1_800_000_000.0 + 30 * DAY
    assert len(store.train_rows("default", 30)[0]) == 1 and store.train_rows("default", 30)[0][0][3] == 800
    assert (
        sum(store.train_record(key_id, "default", ("low-a", "low-b"), False, BOTH_FAILED, **LIMITS) for _ in range(300))
        == 200
    )
    # Once every job is older than the window, none of it counts, and the next write deletes the rows.
    clock.time += 31 * DAY
    assert store.train_rows("default", 30) == ([], [])
    assert shared_state(store, settings, "default", CLASS_ID, ADDRESSES)[0].records() == []
    assert any(row[0] == "evidence_pairs" and row[2] == "default" for row in store.train_dump())
    assert store.train_record(key_id, "default", ("low-a", "low-b"), True, BOTH_PASSED, **LIMITS)
    assert store.train_dump() == [
        ("evidence_pairs", key_id, "default", store.day_number(), "low-a", "low-b", 1, 1),
        ("evidence_providers", key_id, "default", store.day_number(), "low-a", 1, 1),
        ("evidence_providers", key_id, "default", store.day_number(), "low-b", 1, 1),
        ("evidence_days", key_id, "default", store.day_number(), 1),
    ]


def test_only_charged_jobs_that_ended_with_an_answer_train(make_service: MakeService) -> None:
    providers = three_providers()
    service = make_service(providers, **fast())
    key_id, _, auth = service.new_key(100_000_000)
    balance = service.store.balance(key_id)
    # No provider answers: the job is refunded in full, nothing is charged, and nothing is learned.
    for index in range(10):
        body = service.client.post("/v1/answers", json={"prompt": f"silent-{index}"}, headers=auth).json()
        assert body["status"] == "no_answer" and body["charged"] == 0
    assert service.store.balance(key_id) == balance and service.store.train_dump() == []

    # A job stopped by a spend cap: with every call refused it is rejected outright, and when only one
    # low-cost call is refused the job still resolves and is charged, but it must not count against
    # the provider the service itself cut off.
    real_answer = providers.answer

    def refuse(models: set[str]):  # type: ignore[no-untyped-def]
        def answer(model: str, task: Task) -> ModelAnswer:
            if model in models:
                raise SpendCapExceeded("key")
            return real_answer(model, task)

        return answer

    providers.answer = refuse({"low-a", "low-b", "low-c", "trusted"})  # type: ignore[method-assign]
    assert service.client.post("/v1/answers", json={"prompt": "q0"}, headers=auth).status_code == 429
    providers.answer = refuse({"low-a", "low-c"})  # type: ignore[method-assign]
    for index in range(1, 9):
        body = service.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth).json()
        if "error" not in body:
            assert body["status"] == "resolved" and body["charged"] > 0
    assert service.store.balance(key_id) < balance  # some of those were charged
    assert service.store.train_dump() == []

    # A normal charged job does train, agreed or resolved.
    providers.answer = real_answer  # type: ignore[method-assign]
    for index in range(10, 16):
        assert service.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=auth).json()["charged"] > 0
    records, _ = state(service)
    assert sum(record.jobs for record in records) == 6


def test_revoking_a_key_removes_its_influence_immediately(make_service: MakeService) -> None:
    providers = three_providers()
    service = make_service(providers, **fast())
    good_id, _, good_auth = service.new_key(100_000_000)
    bad_id, _, bad_auth = service.new_key(100_000_000)
    for index in range(10):
        service.client.post("/v1/answers", json={"prompt": f"q{index}"}, headers=good_auth)
    honest = state(service)
    for _ in range(40):  # the second key reports the good pair disagreeing and failing
        service.store.train_record(bad_id, "default", ("low-a", "low-b"), False, BOTH_FAILED, **LIMITS)
    assert state(service) != honest
    stored = service.store.train_dump()

    assert service.store.revoke_key(bad_id)
    assert state(service) == honest  # the very next read: exactly what the honest key alone had built
    assert service.store.train_dump() == stored  # the rows are kept for the record, only no longer read
    assert service.client.post("/v1/answers", json={"prompt": "q0"}, headers=bad_auth).status_code == 401
    assert all(key_id == good_id for key_id, *_ in service.store.train_rows("default", 30)[0])
