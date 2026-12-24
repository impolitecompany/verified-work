"""Which copies of the service are alive, so that a deployment can start the new one before it stops the old.

Every process has a row it renews. Work that lives in one process's memory (a benchmark run, a shadow job)
names its owner, and is given up only when that owner stopped renewing: a new copy must not fail the work of
the old one while both run. A lease lets one copy at a time do a job that needs no second pair of hands.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable

from .db import Database

logger = logging.getLogger("vw_service")
BEAT_SECONDS = 10
DEAD_SECONDS = 6 * BEAT_SECONDS
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS service_instances (id TEXT PRIMARY KEY, beat_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS service_leases (name TEXT PRIMARY KEY, holder TEXT NOT NULL, until_at BIGINT NOT NULL)",
)
# For a WHERE clause: rows no live process is working on. Its one parameter is `Instances.cutoff()`.
ORPHANED = "(owner IS NULL OR owner NOT IN (SELECT id FROM service_instances WHERE beat_at >= ?))"


class Instances:
    def __init__(self, database: Database, clock: Callable[[], int]) -> None:
        self._db, self._now = database, clock
        self.id = secrets.token_hex(8)
        with self._db.begin(True) as con:
            for statement in SCHEMA:
                con.execute(statement)
        self.beat()

    def cutoff(self) -> int:
        return int(self._now()) - DEAD_SECONDS

    def beat(self) -> None:
        now = int(self._now())
        with self._db.begin(True) as con:
            if con.execute("UPDATE service_instances SET beat_at = ? WHERE id = ?", (now, self.id)).rowcount == 0:
                con.execute("INSERT INTO service_instances (id, beat_at) VALUES (?, ?)", (self.id, now))
            con.execute("DELETE FROM service_instances WHERE beat_at < ?", (now - 86_400,))

    def lease(self, name: str, seconds: int) -> bool:
        now = int(self._now())
        with self._db.begin(True) as con:
            row = con.execute("SELECT holder, until_at FROM service_leases WHERE name = ?", (name,)).fetchone()
            if row is not None and str(row[0]) != self.id and int(row[1]) > now:
                return False
            con.execute("DELETE FROM service_leases WHERE name = ?", (name,))
            con.execute("INSERT INTO service_leases (name, holder, until_at) VALUES (?, ?, ?)", (name, self.id, now + seconds))
        return True

    def release(self, name: str) -> None:
        with self._db.begin(True) as con:
            con.execute("DELETE FROM service_leases WHERE name = ? AND holder = ?", (name, self.id))

    def watch_in_thread(self) -> threading.Event:
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(BEAT_SECONDS):
                try:
                    self.beat()
                except Exception:
                    logger.exception("the heartbeat of this instance could not be renewed")

        threading.Thread(target=loop, daemon=True, name="instance-beat").start()
        return stop
