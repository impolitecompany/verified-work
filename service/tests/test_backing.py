"""The alarm for paid credit that the custodial caller's credit at the contract does not cover."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from vw_client.settlement_backend import RpcError

from vw_service.backing import LOOK_EVERY, RETRY_EVERY, BackingWatch
from vw_service.store import DAY, Store


class Bench:
    def __init__(self, tmp_path: Path) -> None:
        self.now, self.credit, self.held, self.down = 1_000_000.0, 0, 0, False
        self.store = Store(str(tmp_path / "backing.sqlite3"), lambda: self.now)
        self.watch = BackingWatch(self.store, self.read, lambda: self.held, lambda: self.now)

    def read(self) -> int:
        if self.down:
            raise RpcError("no node")
        return self.credit

    def look(self) -> str:
        self.now += LOOK_EVERY
        return self.watch.run_once()


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


def alerts(caplog: pytest.LogCaptureFixture) -> list[str]:
    found = []
    for record in caplog.records:
        try:
            line = json.loads(record.getMessage())
        except ValueError:
            continue
        if line.get("event") == "alert":
            assert line["source"] == "backing"
            found.append(line["message"])
    return found


def test_paid_credit_above_the_free_contract_credit_raises_one_alert_a_day(bench: Bench, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    key, _ = bench.store.create_key("buyer")
    bench.store.credit(key, 10_000_000, "card", funding="paid")
    bench.credit = 10_000_000
    assert bench.watch.run_once() == "covered" and bench.watch.run_once() == "waiting"
    bench.held = 1  # an open job's budget is not there to back credit
    assert bench.look() == "short" and bench.look() == "short"
    assert len(alerts(caplog)) == 1 and "10000000 micro-dollars of paid credit" in alerts(caplog)[0] and "9999999 free" in alerts(caplog)[0]
    bench.now += DAY
    assert bench.watch.run_once() == "short" and len(alerts(caplog)) == 2
    bench.held = 0
    assert bench.look() == "covered"
    bench.credit = 9_999_999
    assert bench.look() == "short" and len(alerts(caplog)) == 3  # a new shortfall is said at once


def test_trial_credit_and_dead_wallets_are_not_counted(bench: Bench, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    trial, _ = bench.store.create_key("trial")
    bench.store.credit(trial, 5_000_000, "gift", funding="trial")
    gone, _ = bench.store.create_key("revoked")
    bench.store.credit(gone, 7_000_000, "card", funding="paid")
    bench.store.revoke_key(gone)
    assert bench.store.paid_credit_outstanding() == 0 and bench.watch.run_once() == "covered"
    with bench.store.database.begin(True) as con:  # an account can make a new key for the wallet of a revoked one
        con.execute(
            "INSERT INTO accounts (email_key, contact, created_at, wallet_key_id) VALUES ('k', 'a@example.com', 0, ?)", (gone,)
        )
    assert bench.store.paid_credit_outstanding() == 7_000_000
    assert bench.look() == "short" and len(alerts(caplog)) == 1


def test_an_unreadable_contract_is_tried_again_soon_and_says_nothing(bench: Bench, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    key, _ = bench.store.create_key("buyer")
    bench.store.credit(key, 1, "card", funding="paid")
    bench.down = True
    assert bench.watch.run_once() == "failed" and bench.watch.run_once() == "waiting" and not alerts(caplog)
    bench.now += RETRY_EVERY
    bench.down = False
    assert bench.watch.run_once() == "short" and len(alerts(caplog)) == 1
