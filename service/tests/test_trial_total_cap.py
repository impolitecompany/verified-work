"""The lifetime cap on trial credit spending (`VW_TRIAL_CREDIT_TOTAL_SPEND_USD`): all accounts together may spend
at most that much trial credit over the deployment's life, holds counted from the moment they are taken, so jobs
running together cannot pass it. Once it is reached, jobs paid from trial credit are refused with
`402 trial_credit_ended`, shadow jobs too, and paid credit keeps working. Scripted models."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from account_harness import PRICE, build, dev_signup
from test_answer_deadline import SLOW_NOBODY, GatedProviders, poll_until_done

from vw_service.config import ConfigError, Settings
from vw_service.store import DAY, LIFETIME_DAY, TRIAL_SPEND_BUCKET

AGREE = "What is 6 * 7?"


def lifetime_spent(world: object) -> int:
    store = world.store  # type: ignore[attr-defined]
    with store.database.begin(False) as con:
        row = con.execute("SELECT nano FROM spend WHERE day = ? AND bucket = ?", (LIFETIME_DAY, TRIAL_SPEND_BUCKET)).fetchone()
    return 0 if row is None else int(row[0]) // 1000


def test_the_cap_is_reached_exactly_and_paid_credit_keeps_working(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(total_trial_spend_micro=2 * PRICE))
    world.providers.script(AGREE, "42", "42")
    ada, bob = world.sign_up("ada@example.com"), world.sign_up("bob@example.com")
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=ada["auth"]).status_code == 200
    # A job with no answer gives its hold back: it does not count.
    assert world.client.post("/v1/answers", json={"prompt": "nothing"}, headers=bob["auth"]).json()["charged"] == 0
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=bob["auth"]).status_code == 200
    assert lifetime_spent(world) == 2 * PRICE
    for who in (ada, bob):
        ended = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=who["auth"])
        error = ended.json()["error"]
        assert ended.status_code == 402 and error["code"] == "trial_credit_ended", ended.text
        assert error["price"] == PRICE and error["trial"] == 10_000_000 - PRICE and error["paid"] == 0
    # Not a daily limit: tomorrow is the same.
    world.advance(DAY)
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=ada["auth"]).status_code == 402
    # Paid credit pays; the trial credit is left untouched.
    world.store.credit(ada["key_id"], PRICE, "test", funding="paid")
    paid = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=ada["auth"])
    assert paid.status_code == 200 and paid.json()["charged"] == PRICE
    key = world.store.get_key(ada["key_id"])
    assert key is not None and key.paid_micro == 0 and key.trial_micro == 10_000_000 - PRICE
    assert lifetime_spent(world) == 2 * PRICE
    # Shadow jobs paid from trial credit are refused the same way.
    shadow = world.client.post("/v1/shadow", json={"task": AGREE, "their_answer": "42"}, headers=bob["auth"])
    assert shadow.status_code == 402 and shadow.json()["error"]["code"] == "trial_credit_ended"


def test_a_running_job_holds_its_share_of_the_cap(tmp_path: Path) -> None:
    providers = GatedProviders()
    world = build(tmp_path, providers=providers, answer_wait_seconds=0.2, signup=dev_signup(total_trial_spend_micro=PRICE))
    providers.script(AGREE, "42", "42")
    ada, bob = world.sign_up("ada@example.com"), world.sign_up("bob@example.com")
    pending = world.client.post("/v1/answers", json={"prompt": SLOW_NOBODY}, headers=ada["auth"])
    assert pending.status_code == 202 and lifetime_spent(world) == PRICE
    # While the first job holds the whole allowance, nobody else can spend trial credit.
    refused = world.client.post("/v1/answers", json={"prompt": AGREE}, headers=bob["auth"])
    assert refused.status_code == 402 and refused.json()["error"]["code"] == "trial_credit_ended"
    # It ends with no answer: its hold comes back, and with it the allowance.
    providers.gate.set()
    assert poll_until_done(world, pending.json()["poll_url"], ada["auth"]).json()["charged"] == 0
    assert lifetime_spent(world) == 0
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=bob["auth"]).status_code == 200
    assert lifetime_spent(world) == PRICE


def test_concurrent_holds_never_pass_the_cap(tmp_path: Path) -> None:
    world = build(tmp_path, signup=dev_signup(total_trial_spend_micro=5 * PRICE))
    keys = []
    for index in range(12):
        key_id, _ = world.store.create_key(f"k{index}")
        world.store.credit(key_id, 10 * PRICE, "trial", funding="trial")
        keys.append(key_id)
    taken: list[bool] = []
    start = threading.Barrier(len(keys))

    def hold(key_id: int) -> None:
        start.wait()
        taken.append(world.store.debit(key_id, PRICE, f"hold:{key_id}", trial_total_cap_micro=5 * PRICE))

    threads = [threading.Thread(target=hold, args=(key_id,)) for key_id in keys]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert taken.count(True) == 5 and lifetime_spent(world) == 5 * PRICE


def test_trial_credit_spent_before_the_counter_existed_counts(tmp_path: Path) -> None:
    world = build(tmp_path)
    world.providers.script(AGREE, "42", "42")
    ada = world.sign_up("ada@example.com")
    assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=ada["auth"]).status_code == 200
    with world.store.database.begin(True) as con:  # as in a database from before the lifetime counter
        con.execute("DELETE FROM spend WHERE day = ?", (LIFETIME_DAY,))
    assert world.store.trial_spend_left(None, PRICE) == (None, 0)
    assert lifetime_spent(world) == PRICE


def test_the_setting_is_optional_and_validated() -> None:
    assert Settings.from_env({}).signup.total_trial_spend_micro is None
    assert Settings.from_env({"VW_TRIAL_CREDIT_TOTAL_SPEND_USD": " "}).signup.total_trial_spend_micro is None
    assert Settings.from_env({"VW_TRIAL_CREDIT_TOTAL_SPEND_USD": "5"}).signup.total_trial_spend_micro == 5_000_000
    for bad in ("-1", "five", "0.0000001"):
        with pytest.raises(ConfigError):
            Settings.from_env({"VW_TRIAL_CREDIT_TOTAL_SPEND_USD": bad})


def test_without_the_setting_nothing_changes(tmp_path: Path) -> None:
    world = build(tmp_path)
    world.providers.script(AGREE, "42", "42")
    ada = world.sign_up("ada@example.com")
    for _ in range(3):
        assert world.client.post("/v1/answers", json={"prompt": AGREE}, headers=ada["auth"]).status_code == 200
    assert lifetime_spent(world) == 3 * PRICE
