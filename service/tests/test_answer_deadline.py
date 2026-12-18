"""Answers under a deadline: a job still running at `VW_ANSWER_WAIT_SECONDS` is answered 202 and keeps running;
`GET /v1/answers/{id}` returns 202 until it is done and then the body the request would have returned. Per-job
billing charges a job once, when it completed with an answer, however often it is polled, and gives the hold
back otherwise, including when the process running the job dies. Scripted models; a gate holds a job open."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from account_harness import PRICE, World, build
from conftest import FakeProviders

from vw_service.answer_jobs import STALE_SECONDS, AnswerJobs
from vw_service.config import ConfigError, Settings
from vw_service.providers import ModelAnswer, Task

AGREE, SLOW, SLOW_NOBODY = "What is 6 * 7?", "Take your time: 6 * 7?", "Take your time: unanswerable."


class GatedProviders(FakeProviders):
    """Calls for a prompt that starts with 'Take your time' wait until the gate opens."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = threading.Event()

    def answer(self, model: str, task: Task) -> ModelAnswer:
        if task.prompt.startswith("Take your time"):
            assert self.gate.wait(30), "the gate was never opened"
        return super().answer(model, task)


def world_with_gate(tmp_path: Path, **overrides: Any) -> tuple[World, GatedProviders]:
    providers = GatedProviders()
    providers.script(AGREE, "42", "42")
    providers.script(SLOW, "42", "42")
    world = build(tmp_path, providers=providers, answer_wait_seconds=0.2, **overrides)
    return world, providers


def poll_until_done(world: World, url: str, headers: dict[str, str], timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        response = world.client.get(url, headers=headers)
        if response.status_code != 202 or time.monotonic() > deadline:
            return response
        time.sleep(0.02)


def job_costs(world: World) -> int:
    with world.store.database.begin(False) as con:
        return int(con.execute("SELECT COUNT(*) FROM job_costs").fetchone()[0])


def test_a_fast_job_is_answered_as_before(tmp_path: Path) -> None:
    world, _ = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    answered = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=owner["auth"])
    assert answered.status_code == 200 and answered.json()["answer"] == "42" and answered.json()["charged"] == PRICE


def test_a_slow_job_is_answered_202_then_polled_and_charged_once(tmp_path: Path) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    pending = world.client.post("/v1/answers", json={"prompt": SLOW}, headers=owner["auth"])
    assert pending.status_code == 202, pending.text
    body = pending.json()
    assert body["status"] == "pending" and body["poll_url"] == f"/v1/answers/{body['id']}"
    assert pending.headers["location"] == body["poll_url"] and int(pending.headers["retry-after"]) > 0
    # Still running: 202 again; the price is held, nothing is recorded yet.
    again = world.client.get(body["poll_url"], headers=owner["auth"])
    assert again.status_code == 202 and again.json()["status"] == "pending"
    assert world.store.balance(owner["key_id"]) == 10_000_000 - PRICE and job_costs(world) == 0

    # Another account's key, and no key, see nothing.
    other = world.sign_up("bob@example.com")
    assert world.client.get(body["poll_url"], headers=other["auth"]).status_code == 404
    assert world.client.get(body["poll_url"]).status_code == 404
    assert world.client.get("/v1/answers/ans_nothing", headers=owner["auth"]).status_code == 404

    providers.gate.set()
    done = poll_until_done(world, body["poll_url"], owner["auth"])
    assert done.status_code == 200, done.text
    result = done.json()
    assert result["answer"] == "42" and result["charged"] == PRICE and result["pricing"] == "per_job"
    assert result["balance"] == 10_000_000 - PRICE
    # The same body however often it is polled, and charged exactly once.
    for _ in range(3):
        assert world.client.get(body["poll_url"], headers=owner["auth"]).json() == result
    assert world.store.balance(owner["key_id"]) == 10_000_000 - PRICE and job_costs(world) == 1
    receipt = world.client.get(f"/v1/receipts/{result['receipt_id']}", headers=owner["auth"])
    assert receipt.status_code == 200 and receipt.json()["charged"] == PRICE


def test_a_slow_job_without_an_answer_is_not_charged(tmp_path: Path) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    pending = world.client.post("/v1/answers", json={"prompt": SLOW_NOBODY}, headers=owner["auth"])
    assert pending.status_code == 202
    assert world.store.balance(owner["key_id"]) == 10_000_000 - PRICE  # held while it runs
    providers.gate.set()
    done = poll_until_done(world, pending.json()["poll_url"], owner["auth"]).json()
    assert done["status"] == "no_answer" and done["charged"] == 0 and done["balance"] == 10_000_000
    assert world.store.balance(owner["key_id"]) == 10_000_000 and job_costs(world) == 0
    # The trial credit came back as trial credit.
    key = world.store.get_key(owner["key_id"])
    assert key is not None and key.trial_micro == 10_000_000


def test_a_job_whose_process_died_gets_its_hold_back_and_a_late_finish_charges_nothing(tmp_path: Path) -> None:
    world, providers = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    pending = world.client.post("/v1/answers", json={"prompt": SLOW}, headers=owner["auth"])
    assert pending.status_code == 202
    url = pending.json()["poll_url"]
    jobs: AnswerJobs = world.app.state.answer_jobs
    jobs.close()  # its heartbeat stops, as if the process had died

    # A process started while the job's heartbeat is fresh leaves it alone (it may belong to a live process).
    AnswerJobs(world.store, world.app.state.billing, 1.0, watch=False)
    assert world.client.get(url, headers=owner["auth"]).status_code == 202
    assert world.store.balance(owner["key_id"]) == 10_000_000 - PRICE

    world.advance(STALE_SECONDS + 1)
    restarted = AnswerJobs(world.store, world.app.state.billing, 1.0, watch=False)
    interrupted = world.client.get(url, headers=owner["auth"])
    assert interrupted.status_code == 503 and interrupted.json()["error"]["code"] == "job_interrupted"
    key = world.store.get_key(owner["key_id"])
    assert key is not None and key.balance_micro == 10_000_000 and key.trial_micro == 10_000_000
    assert restarted.sweep() == 0  # given back once

    # The job finishes late in the "dead" process: its result is not kept and nothing is charged.
    providers.gate.set()
    deadline = time.monotonic() + 10
    while providers.calls.count(("low-b", SLOW)) == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    assert world.client.get(url, headers=owner["auth"]).status_code == 503
    assert world.store.balance(owner["key_id"]) == 10_000_000 and job_costs(world) == 0


def test_trial_runs_follow_the_same_deadline(tmp_path: Path) -> None:
    world, providers = world_with_gate(tmp_path)
    pending = world.client.post("/v1/try", json={"prompt": SLOW})
    assert pending.status_code == 202
    providers.gate.set()
    done = poll_until_done(world, pending.json()["poll_url"], {})
    assert done.status_code == 200 and done.json()["answer"] == "42" and done.json()["trial"]["runs_left_today"] >= 0


def test_errors_inside_the_deadline_are_answered_as_before(tmp_path: Path) -> None:
    world, _ = world_with_gate(tmp_path)
    owner = world.sign_up("ada@example.com")
    refused = world.client.post("/v1/answers", json={"prompt": "not scripted at all"}, headers=owner["auth"])
    # FakeProviders answers anything with an empty answer: a no_answer job, not charged.
    assert refused.status_code == 200 and refused.json()["charged"] == 0
    bad = world.client.post("/v1/answers", json={"prompt": AGREE, "task_class": "nope"}, headers=owner["auth"])
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "unknown_task_class"
    assert world.store.balance(owner["key_id"]) == 10_000_000  # refused before anything was held


@pytest.mark.parametrize("raw", ["0", "-1", "30", "29.5", "abc", "nan"])
def test_the_wait_setting_must_stay_under_the_gateway_limit(raw: str) -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({"VW_ANSWER_WAIT_SECONDS": raw})


def test_the_wait_setting_defaults_to_25_seconds() -> None:
    assert Settings.from_env({}).answer_wait_seconds == 25
    assert Settings.from_env({"VW_ANSWER_WAIT_SECONDS": "10.5"}).answer_wait_seconds == 10.5
