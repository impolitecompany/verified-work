"""Rate windows: fixed lengths and the calendar month used for the monthly trial allowance."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from vw_service.config import ConfigError, Settings
from vw_service.store import DAY, MONTH, Store, window_bounds


def at(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp())


def test_month_bounds_are_the_utc_calendar_month_including_december() -> None:
    assert window_bounds(at("2026-12-19T17:00:00"), MONTH) == (at("2026-12-01T00:00:00"), at("2027-01-01T00:00:00"))
    assert window_bounds(at("2027-02-28T23:59:59"), MONTH) == (at("2027-02-01T00:00:00"), at("2027-03-01T00:00:00"))
    assert window_bounds(at("2026-12-19T17:00:00"), DAY) == (at("2026-12-19T00:00:00"), at("2026-12-20T00:00:00"))


def test_a_monthly_count_survives_other_scopes_and_resets_on_the_first(tmp_path: Path) -> None:
    now = [at("2026-12-02T10:00:00")]
    store = Store(str(tmp_path / "w.sqlite3"), clock=lambda: now[0])
    for _ in range(5):
        assert store.window_hit("trial", "ip1", MONTH, 5)
    assert not store.window_hit("trial", "ip1", MONTH, 5)
    # Weeks later, per-minute traffic of another scope runs its own cleanup: the monthly count stays.
    now[0] = at("2026-12-28T10:00:00")
    assert store.window_hit("ip", "ip1", 60, 100)
    assert store.window_count("trial", "ip1", MONTH) == 5
    assert not store.window_hit("trial", "ip1", MONTH, 5)
    now[0] = at("2027-01-01T00:00:01")
    assert store.window_count("trial", "ip1", MONTH) == 0
    assert store.window_hit("trial", "ip1", MONTH, 5)


def test_fixed_windows_still_drop_their_old_rows(tmp_path: Path) -> None:
    now = [at("2026-12-01T10:00:00")]
    store = Store(str(tmp_path / "w.sqlite3"), clock=lambda: now[0])
    assert store.window_hit("signup", "ip1", DAY, 5)
    now[0] = at("2026-12-05T10:00:00")
    assert store.window_hit("signup", "ip2", DAY, 5)
    with store._db.begin(False) as con:
        rows = con.execute("SELECT subject FROM windows WHERE scope = 'signup'").fetchall()
    assert [row[0] for row in rows] == ["ip2"]


def test_the_old_daily_trial_variable_refuses_to_start() -> None:
    """An operator's old daily limit must not be dropped silently now that the allowance is monthly."""
    with pytest.raises(ConfigError, match="VW_TRIAL_RUNS_PER_IP_PER_DAY is gone"):
        Settings.from_env({"VW_TRIAL_RUNS_PER_IP_PER_DAY": "0"})
    assert Settings.from_env({"VW_TRIAL_RUNS_PER_IP_PER_MONTH": "3"}).trial_runs_per_ip_per_month == 3
