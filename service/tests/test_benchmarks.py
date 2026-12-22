"""The benchmark endpoints on scripted models: limits, the budget, what is stored and for how long, deletion,
the paid flag and the stats. No test makes a model call or any other network call."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import database_url_for_test
from fastapi.testclient import TestClient
from vw_client.benchmark import Example, Model, RunConfig, ScriptedAccess, Task, usd_to_nano
from vw_client.benchmark_demo import DemoSet, demo_set

from vw_service import admin
from vw_service.app import create_app
from vw_service.benchmarks import BenchmarkSetup, BenchmarkStore, setup_from_env
from vw_service.config import BenchmarkSettings, ConfigError, Settings
from vw_service.store import DAY, Store
from vw_service.token_vault import TokenCipher

KEY = TokenCipher(bytes(range(32)))


@dataclass
class Bench:
    client: TestClient
    store: Store
    settings: Settings
    demo: DemoSet
    clock: list[float]
    calls: list[int]

    def key(self, label: str = "buyer") -> tuple[int, dict[str, str]]:
        key_id, raw = self.store.create_key(label)
        return key_id, {"Authorization": f"Bearer {raw}"}

    def body(self, count: int = 100, **extra: Any) -> dict[str, Any]:
        task = {k: v for k, v in self.demo.task.items() if k != "catalog_file"}
        task["catalog"] = [{"id": item, "description": text} for item, text in self.demo.catalog]
        rows = [{k: v for k, v in row.items() if k != "kind"} for row in self.demo.rows[:count]]
        return {"task": task, "examples": rows, "current_cost_usd_per_call": "0.004"} | extra

    @property
    def db(self) -> Any:
        return self.client.app.state.benchmarks  # type: ignore[attr-defined]


def setup_for(demo: DemoSet, cipher: TokenCipher | None, calls: list[int]) -> BenchmarkSetup:
    config = RunConfig.from_json(demo.config)

    def models(task: Task, examples: Sequence[Example]) -> Mapping[str, Model]:
        by_input = {row["input"]: row["id"] for row in demo.rows}
        built = {}
        for name, spec in demo.config["models"].items():
            outputs = {task.prompt(e.input): demo.outputs[name].get(by_input.get(e.input, ""), "") for e in examples}
            prices = (usd_to_nano(spec["input_usd_per_mtok"]), usd_to_nano(spec["output_usd_per_mtok"]))
            access = ScriptedAccess(outputs, in_nano_per_mtok=prices[0], out_nano_per_mtok=prices[1], tokens_out=spec["tokens_out"])
            built[name] = Model(name, access, spec["family"], *prices, max_tokens=256, overhead_tokens=0, live=False)
        calls.append(len(examples))
        return built

    return BenchmarkSetup(config, models, cipher)


def make(tmp_path: Path, cipher: TokenCipher | None = KEY, configured: bool = True, **limits: Any) -> Bench:
    demo, clock, calls = demo_set("orders"), [1_800_000_000.0], []
    # These tests cover the paid flow: a nonzero price (free runs are in test_free_benchmarks.py).
    settings = Settings(
        db_path=str(tmp_path / "bench.sqlite3"), database_url=database_url_for_test(),
        benchmark=BenchmarkSettings(**({"price_micro": 49_000_000} | limits)),
    )  # fmt: skip
    store = Store(settings.database, clock=lambda: clock[0])
    setup = setup_for(demo, cipher, calls) if configured else None
    app = create_app(settings, providers=None, store=store, benchmark=setup)
    return Bench(TestClient(app), store, settings, demo, clock, calls)


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return make(tmp_path)


def test_a_benchmark_runs_in_the_background_and_returns_the_three_reports(bench: Bench, caplog: pytest.LogCaptureFixture) -> None:
    _, auth = bench.key()
    with caplog.at_level(logging.INFO, logger="vw_service"):
        logging.getLogger("vw_service").propagate = True
        created = bench.client.post("/v1/benchmarks", json=bench.body(), headers=auth)
    assert created.status_code == 202, created.text
    queued = created.json()
    assert queued["status"] == "queued" and queued["examples_total"] == 100 and queued["price_usd"] == "49.000000"
    assert queued["paid"] is False and queued["report_stored"] == "encrypted" and queued["budget_usd"] == "5.000000"
    done = bench.client.get(queued["status_url"], headers=auth).json()
    assert done["status"] == "done" and done["examples_done"] == 100 and done["paid"] is False
    assert done["expires_at"] == done["created_at"] + 30 * DAY
    report = done["report"]
    # The same numbers as the buyer's own offline run of this dataset (client/tests/fixtures snapshot).
    snapshot = json.loads((Path(__file__).parents[2] / "client/tests/fixtures/benchmark_demo_snapshot.json").read_text())
    assert report["scorecard"] == snapshot["orders"]["scorecard"] and report["decision"]["rule"] == snapshot["orders"]["decision"]["rule"]
    assert report["contract_terms"]["fee_bps"] == 200 and report["contract_terms"]["flat_fee_units"] == 500
    assert report["changed_answers"] and report["changed_answers"][0]["input"].startswith("Order PO-")

    page = bench.client.get(queued["status_url"] + "?format=html", headers=auth)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html") and "Decision summary" in page.text
    assert page.headers["cache-control"] == "no-store"
    text = bench.client.get(queued["status_url"] + "?format=markdown", headers=auth)
    assert text.headers["content-type"].startswith("text/markdown") and "## Scorecard" in text.text
    assert bench.client.get(queued["status_url"] + "?format=pdf", headers=auth).status_code == 422

    # Nothing of the examples is in the logs or readable in the database file.
    lines = "\n".join(record.getMessage() for record in caplog.records)
    assert "benchmark_queued" in lines and "benchmark_done" in lines and '"origin":"benchmark"' in lines
    stored = bench.db.raw_report(queued["id"])
    assert stored.startswith("enc1:")
    with bench.store.database.begin(False) as con:
        raw = b"".join(str(row).encode() for row in con.execute("SELECT * FROM benchmarks").fetchall())
    for needle in ("Order PO-", "OATMLK", "Oat milk", "pack size"):
        assert needle not in lines and needle.encode() not in raw


def test_limits_are_enforced_before_anything_runs(bench: Bench) -> None:
    _, auth = bench.key()

    def refused(body: dict[str, Any], headers: dict[str, str] = auth) -> tuple[int, str]:
        response = bench.client.post("/v1/benchmarks", json=body, headers=headers)
        return response.status_code, response.json()["error"]["code"]

    extra = bench.body()
    extra["examples"] = extra["examples"] + [extra["examples"][0] | {"id": "one-more"}]
    assert refused(extra) == (422, "bad_example_count")
    assert refused(bench.body(0)) == (422, "bad_example_count")
    assert refused(bench.body(budget_usd="5.01")) == (422, "bad_budget")
    assert refused(bench.body(budget_usd="0")) == (422, "bad_budget")
    long_input = bench.body(2)
    long_input["examples"][1]["input"] = "x" * 4001
    assert refused(long_input) == (422, "input_too_long")
    bad_rule = bench.body(2)
    bad_rule["task"]["rule"] = "fuzzy"
    assert refused(bad_rule) == (422, "bad_task")
    no_catalog = bench.body(2)
    no_catalog["task"]["catalog"] = []
    assert refused(no_catalog) == (422, "bad_task")
    for field in ("catalog_file", "answer_pattern"):  # no file is read and no caller-supplied pattern is run
        unknown = bench.body(2)
        unknown["task"][field] = "x"
        assert refused(unknown) == (422, "invalid_request")
    unlabelled = bench.body(3)
    for example in unlabelled["examples"]:
        example["label"] = "NOT-IN-CATALOG"
    assert refused(unlabelled) == (422, "no_eligible_examples")
    assert bench.client.post("/v1/benchmarks", json=bench.body(2)).status_code == 401
    assert refused(bench.body(2), {"Authorization": "Bearer vw_nope"})[0] == 401
    assert bench.calls == [] and bench.db.listing() == []


def test_the_budget_stops_the_run_and_the_report_is_marked_partial(bench: Bench) -> None:
    _, auth = bench.key()
    queued = bench.client.post("/v1/benchmarks", json=bench.body(budget_usd="0.05"), headers=auth).json()
    done = bench.client.get(queued["status_url"], headers=auth).json()
    report = done["report"]
    assert done["status"] == "done" and report["partial"] is True and report["stopped"] == "spending_ceiling"
    assert 0 < done["examples_done"] < 100 and report["counts"]["not_run"] == 100 - done["examples_done"]
    assert float(report["spending"]["spent_usd"]) <= 0.05 and report["decision"]["decision"] == "collect more evidence"


def test_exclusions_are_reported_and_only_eligible_examples_run(bench: Bench) -> None:
    _, auth = bench.key()
    body = bench.body(40)
    body["examples"][0]["label"] = ""
    body["examples"][1]["exclude"] = "customer withdrew it"
    body["examples"][2]["id"] = body["examples"][3]["id"]
    queued = bench.client.post("/v1/benchmarks", json=body, headers=auth).json()
    assert queued["examples_total"] == 37 and queued["excluded"] == 3
    counts = bench.client.get(queued["status_url"], headers=auth).json()["report"]["counts"]
    assert counts["submitted"] == 40 and counts["completed"] == 37
    assert counts["exclusions"] == {"duplicate_id": 1, "marked: customer withdrew it": 1, "missing_label": 1}


def test_a_report_is_private_to_its_key_and_can_be_deleted(bench: Bench) -> None:
    _, auth = bench.key()
    _, other = bench.key("somebody else")
    queued = bench.client.post("/v1/benchmarks", json=bench.body(30), headers=auth).json()
    url = queued["status_url"]
    assert bench.client.get(url, headers=other).status_code == 404 and bench.client.delete(url, headers=other).status_code == 404
    assert bench.client.get(url).status_code == 401 and bench.client.get("/v1/benchmarks/bench_none", headers=auth).status_code == 404
    assert bench.client.get(url, headers=auth).json()["report"] is not None
    deleted = bench.client.delete(url, headers=auth)
    assert deleted.status_code == 200 and deleted.json() == {"id": queued["id"], "status": "deleted"}
    after = bench.client.get(url, headers=auth).json()
    assert after["status"] == "deleted" and after["report"] is None and bench.db.raw_report(queued["id"]) is None
    assert bench.client.get(url + "?format=html", headers=auth).status_code == 404


def test_a_run_deleted_while_it_is_under_way_stores_nothing(bench: Bench) -> None:
    key_id, _ = bench.key()
    benchmark_id = bench.db.create(key_id, 5, 1)
    bench.db.progress(benchmark_id, 2)
    assert bench.db.delete(benchmark_id) and not bench.db.delete(benchmark_id)
    bench.db.finish(benchmark_id, {"counts": {"completed": 5}}, 123)
    bench.db.fail(benchmark_id, "Late")
    row = bench.db.get(benchmark_id)
    assert row.status == "deleted" and row.report is None and row.error is None
    assert bench.db.raw_report(benchmark_id) is None


def test_reports_are_removed_after_the_retention_period(tmp_path: Path) -> None:
    bench = make(tmp_path, retention_days=7)
    _, auth = bench.key()
    queued = bench.client.post("/v1/benchmarks", json=bench.body(30), headers=auth).json()
    assert queued["retention_days"] == 7
    bench.clock[0] += 7 * DAY - 1
    assert bench.client.get(queued["status_url"], headers=auth).json()["report"] is not None
    bench.clock[0] += 1
    expired = bench.client.get(queued["status_url"], headers=auth).json()
    assert expired["status"] == "expired" and expired["report"] is None and bench.db.raw_report(queued["id"]) is None
    unpaid = bench.client.get("/v1/info").json()["benchmark"]["stats"]["unpaid"]
    assert (unpaid["runs"], unpaid["examples"]) == (1, 30)  # the counts outlive the report


def test_without_a_data_key_no_benchmark_is_accepted(tmp_path: Path) -> None:
    """A buyer gets the full report or nothing: with no key to seal it, nothing runs and nothing is stored."""
    bench = make(tmp_path, cipher=None)
    _, auth = bench.key()
    refused = bench.client.post("/v1/benchmarks", json=bench.body(40), headers=auth)
    error = refused.json()["error"]
    assert refused.status_code == 503 and error["code"] == "benchmark_storage_off"
    assert "VW_BENCHMARK_DATA_KEY is not set" in error["message"] and bench.calls == [] and bench.db.listing() == []
    info = bench.client.get("/v1/info").json()["benchmark"]
    assert info["available"] is False and "VW_BENCHMARK_DATA_KEY" in info["unavailable_reason"]
    key_id, _ = bench.key("direct")
    benchmark_id = bench.db.create(key_id, 1, 1)
    with pytest.raises(Exception, match="never stored unsealed"):
        bench.db.finish(benchmark_id, {"counts": {"completed": 1}}, 1)
    assert bench.db.raw_report(benchmark_id) is None


def stored_report(bench: Bench, count: int = 30) -> tuple[str, dict[str, str]]:
    _, auth = bench.key()
    queued = bench.client.post("/v1/benchmarks", json=bench.body(count), headers=auth).json()
    assert bench.db.raw_report(queued["id"]) is not None
    return queued["id"], auth


def test_an_idle_service_removes_expired_reports_on_a_timer(tmp_path: Path) -> None:
    """Nobody reads, lists or creates anything: the timer alone must remove the report once it has expired."""
    import time

    bench = make(tmp_path, retention_days=7)
    benchmark_id, _ = stored_report(bench)
    stop = bench.db.watch_in_thread(0.01)
    try:
        time.sleep(0.1)
        assert bench.db.raw_report(benchmark_id) is not None  # not yet expired: the timer leaves it
        bench.clock[0] += 7 * DAY
        deadline = time.monotonic() + 5
        while bench.db.raw_report(benchmark_id) is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bench.db.raw_report(benchmark_id) is None
    finally:
        stop.set()


def test_an_expired_report_is_never_served_even_before_the_purge_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = make(tmp_path, retention_days=7)
    benchmark_id, auth = stored_report(bench)
    monkeypatch.setattr(BenchmarkStore, "purge", lambda self: 0)  # the purge has not run
    bench.clock[0] += 7 * DAY
    assert bench.db.raw_report(benchmark_id) is not None  # still at rest
    row = bench.db.get(benchmark_id)
    assert row.status == "expired" and row.report is None
    body = bench.client.get(f"/v1/benchmarks/{benchmark_id}", headers=auth).json()
    assert body["status"] == "expired" and body["report"] is None
    assert bench.client.get(f"/v1/benchmarks/{benchmark_id}?format=html", headers=auth).status_code == 404


@pytest.mark.parametrize("touch", ["open", "create", "listing", "stats"])
def test_every_way_into_the_store_purges_what_has_expired(tmp_path: Path, touch: str) -> None:
    bench = make(tmp_path, retention_days=7)
    benchmark_id, _ = stored_report(bench)
    other, _ = bench.key("other")
    bench.clock[0] += 7 * DAY
    assert bench.db.raw_report(benchmark_id) is not None
    if touch == "open":  # a restart, or the admin CLI opening the database
        BenchmarkStore(bench.store.database, bench.store.now, None, 7, fresh=False)
    elif touch == "create":
        bench.db.create(other, 1, 1)
    elif touch == "listing":
        bench.db.listing()
    else:
        bench.client.get("/v1/info")
    assert bench.db.raw_report(benchmark_id) is None
    assert [row[2] for row in bench.db.listing() if row[0] == benchmark_id] == ["expired"]


def test_a_run_that_finishes_after_its_expiry_leaves_no_report(tmp_path: Path) -> None:
    bench = make(tmp_path, retention_days=1)
    key_id, _ = bench.key()
    benchmark_id = bench.db.create(key_id, 1, 1)
    bench.clock[0] += DAY
    bench.db.finish(benchmark_id, {"counts": {"completed": 1}}, 1)
    assert bench.db.raw_report(benchmark_id) is None  # never written
    row = bench.db.get(benchmark_id)
    assert row.status == "expired" and row.report is None


def test_unpaid_runs_are_limited_and_counted_apart_until_marked_paid(bench: Bench, capsys: pytest.CaptureFixture[str]) -> None:
    _, auth = bench.key()
    info = bench.client.get("/v1/info").json()["benchmark"]
    assert info["available"] is True and info["price_usd"] == "49.000000" and info["max_examples"] == 100
    assert info["max_budget_usd"] == "5.000000" and info["retention"]["days"] == 30 and "encrypted" in info["retention"]["report"]
    assert info["unavailable_reason"] is None
    terms = info["contract_terms"]  # outside market mode: the configuration's terms
    assert (terms["fee_bps"], terms["flat_fee_units"], terms["flat_fee_usd"]) == (200, 500, "0.000500")
    assert info["stats"]["origin"] == "benchmark" and info["stats"]["unpaid"]["runs"] == info["stats"]["paid"]["runs"] == 0

    first = bench.client.post("/v1/benchmarks", json=bench.body(30), headers=auth).json()
    refused = bench.client.post("/v1/benchmarks", json=bench.body(30), headers=auth)
    assert refused.status_code == 402 and refused.json()["error"]["code"] == "benchmark_unpaid"
    # Deleting the report does not buy another free run.
    bench.client.delete(first["status_url"], headers=auth)
    assert bench.client.post("/v1/benchmarks", json=bench.body(30), headers=auth).status_code == 402
    stats = bench.client.get("/v1/info").json()["benchmark"]["stats"]
    assert (stats["unpaid"]["runs"], stats["unpaid"]["examples"], stats["paid"]["runs"]) == (1, 30, 0)
    assert float(stats["unpaid"]["model_spend_usd"]) > 0

    db = ["--db", bench.settings.database]
    assert admin.main([*db, "list-benchmarks"]) == 0
    assert f"{first['id']}\tkey=1\tdeleted\texamples=30\tunpaid" in capsys.readouterr().out
    assert admin.main([*db, "mark-benchmark-paid", "--id", "bench_missing"]) == 2
    assert admin.main([*db, "mark-benchmark-paid", "--id", first["id"]]) == 0
    stats = bench.client.get("/v1/info").json()["benchmark"]["stats"]
    assert (stats["unpaid"]["runs"], stats["paid"]["runs"], stats["paid"]["examples"]) == (0, 1, 30)
    assert bench.client.get(first["status_url"], headers=auth).json()["paid"] is True
    second = bench.client.post("/v1/benchmarks", json=bench.body(30), headers=auth)
    assert second.status_code == 202
    assert admin.main([*db, "mark-benchmark-paid", "--id", first["id"], "--unpaid"]) == 0
    assert bench.client.get("/v1/info").json()["benchmark"]["stats"]["unpaid"]["runs"] == 2
    # A run under way in the service is not disturbed by the admin CLI opening the database.
    assert bench.client.get(second.json()["status_url"], headers=auth).json()["status"] == "done"


def test_benchmarks_are_off_unless_configured(tmp_path: Path) -> None:
    bench = make(tmp_path, configured=False)
    _, auth = bench.key()
    refused = bench.client.post("/v1/benchmarks", json=bench.body(5), headers=auth)
    assert refused.status_code == 501 and refused.json()["error"]["code"] == "benchmarks_off"
    info = bench.client.get("/v1/info").json()["benchmark"]
    assert info["available"] is False and info["unavailable_reason"] == "not configured" and info["contract_terms"] is None


def test_a_restart_fails_the_runs_it_interrupted(bench: Bench) -> None:
    key_id, _ = bench.key()
    benchmark_id = bench.db.create(key_id, 5, 1)
    bench.db.progress(benchmark_id, 2)
    # A deployment starts the new copy while the old one still runs: the run is left alone.
    restarted = create_app(bench.settings, providers=None, store=bench.store, benchmark=None)
    assert restarted.state.benchmarks.get(benchmark_id).status == "running"
    assert restarted.state.benchmarks.fail_interrupted() == 0
    # Once the old copy has stopped renewing its heartbeat, the run is interrupted.
    with bench.store.database.begin(True) as con:
        con.execute("DELETE FROM service_instances WHERE id <> ?", (restarted.state.instances.id,))
    assert restarted.state.benchmarks.fail_interrupted() == 1
    row = restarted.state.benchmarks.get(benchmark_id)
    assert row.status == "failed" and row.error == "interrupted by a restart"
    assert restarted.state.benchmarks.create(key_id, 5, 1) is not None  # a failed run does not count as unpaid


def test_setup_from_the_environment(tmp_path: Path) -> None:
    settings = BenchmarkSettings()
    assert setup_from_env(settings, {}) is None
    with pytest.raises(ConfigError):
        setup_from_env(settings, {"VW_BENCHMARK_DATA_KEY": "short"})
    config = {
        "ceiling_usd": "1", "contract": {"fee_bps": 200, "flat_fee_units": 500},
        "models": {
            name: {
                "kind": "openai", "base_url": "https://models.example/v1", "model": name, "api_key_env": "BENCH_MODEL_KEY",
                "family": name, "input_usd_per_mtok": "0.1", "output_usd_per_mtok": "0.4",
            }
            for name in ("a", "b", "t")
        },
        "arms": {"cheap_alone": "a", "checked": {"low_cost": ["a", "b"], "trusted": "t"}},
    }  # fmt: skip
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    configured = BenchmarkSettings(config_path=str(path))
    with pytest.raises(ConfigError, match="api_key_env"):
        setup_from_env(configured, {})
    setup = setup_from_env(configured, {"BENCH_MODEL_KEY": "k", "VW_BENCHMARK_DATA_KEY": "11" * 32})
    assert setup is not None and setup.cipher is not None and setup.config.arms.low_cost == ("a", "b")
    path.write_text(json.dumps(config | {"models": {"a": {"kind": "recorded", "path": "x.jsonl"}}, "arms": {"cheap_alone": "a"}}))
    with pytest.raises(ConfigError):
        setup_from_env(configured, {})
    from_env = Settings.from_env({"VW_BENCHMARK_PRICE_USD": "59", "VW_BENCHMARK_MAX_BUDGET_USD": "2.5", "VW_BENCHMARK_RETENTION_DAYS": "14"})
    assert (from_env.benchmark.price_micro, from_env.benchmark.max_budget_nano, from_env.benchmark.retention_days) == (59_000_000, 2_500_000_000, 14)
    with pytest.raises(ConfigError):
        BenchmarkSettings(max_examples=101)
