"""SQLite storage: API keys (hash only), the credit ledger, receipts, evaluations, rate windows, spend.

One short-lived connection per operation, so the store is safe to call from any thread. Money is
integer micro-dollars; model spend is integer nano-dollars. No prompt text is stored anywhere.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

KEY_PREFIX = "vwk_"
DAY = 86_400

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    revoked_at INTEGER,
    balance_micro INTEGER NOT NULL DEFAULT 0 CHECK (balance_micro >= 0)
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id INTEGER NOT NULL REFERENCES keys(id),
    kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')),
    amount_micro INTEGER NOT NULL,
    reference TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    CHECK ((kind = 'credit' AND amount_micro > 0) OR (kind = 'debit' AND amount_micro < 0))
);
CREATE INDEX IF NOT EXISTS ledger_key ON ledger(key_id);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    key_id INTEGER REFERENCES keys(id),
    status TEXT NOT NULL,
    charged_micro INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS receipts_key ON receipts(key_id);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    key_id INTEGER REFERENCES keys(id),
    status TEXT NOT NULL,
    items_total INTEGER NOT NULL,
    items_done INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    finished_at INTEGER,
    result TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS windows (
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (scope, subject, window_start)
);
CREATE TABLE IF NOT EXISTS train_pairs (
    key_id INTEGER NOT NULL REFERENCES keys(id),
    task_class TEXT NOT NULL,
    first TEXT NOT NULL,
    second TEXT NOT NULL,
    jobs INTEGER NOT NULL,
    agreed INTEGER NOT NULL,
    PRIMARY KEY (key_id, task_class, first, second)
);
CREATE TABLE IF NOT EXISTS train_providers (
    key_id INTEGER NOT NULL REFERENCES keys(id),
    task_class TEXT NOT NULL,
    provider TEXT NOT NULL,
    jobs INTEGER NOT NULL,
    passes INTEGER NOT NULL,
    PRIMARY KEY (key_id, task_class, provider)
);
CREATE TABLE IF NOT EXISTS train_days (
    key_id INTEGER NOT NULL REFERENCES keys(id),
    task_class TEXT NOT NULL,
    day TEXT NOT NULL,
    jobs INTEGER NOT NULL,
    PRIMARY KEY (key_id, task_class, day)
);
CREATE TABLE IF NOT EXISTS spend (
    day TEXT NOT NULL,
    bucket TEXT NOT NULL,
    nano INTEGER NOT NULL,
    PRIMARY KEY (day, bucket)
);
"""


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def subject_for_ip(ip: str) -> str:
    """Rate-limit rows hold a hash of the address, not the address. Pseudonymous at best for IPv4."""
    return hashlib.sha256(f"ip:{ip}".encode()).hexdigest()[:32]


@dataclass(frozen=True)
class KeyRow:
    id: int
    label: str
    created_at: int
    balance_micro: int


@dataclass(frozen=True)
class EvaluationRow:
    id: str
    key_id: int | None
    status: str
    items_total: int
    items_done: int
    created_at: int
    finished_at: int | None
    result: dict[str, Any] | None
    error: str | None


class Store:
    def __init__(self, path: str, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        con = sqlite3.connect(self.path, timeout=10.0)
        try:
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript(SCHEMA)
        finally:
            con.close()

    def now(self) -> int:
        return int(self._clock())

    def today(self) -> str:
        return datetime.fromtimestamp(self._clock(), UTC).strftime("%Y-%m-%d")

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        try:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA synchronous = NORMAL")  # safe with WAL: a crash cannot corrupt, only lose the tail
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    # ---- keys --------------------------------------------------------------------------

    def create_key(self, label: str) -> tuple[int, str]:
        """Returns (key id, raw key). The raw key is shown once and never stored; only its SHA-256 is."""
        raw_key = KEY_PREFIX + secrets.token_urlsafe(32)
        with self._tx() as con:
            cursor = con.execute(
                "INSERT INTO keys (key_hash, label, created_at) VALUES (?, ?, ?)",
                (hash_key(raw_key), label, self.now()),
            )
            key_id = cursor.lastrowid
        assert key_id is not None
        return key_id, raw_key

    def find_key(self, raw_key: str) -> KeyRow | None:
        """Lookup by hash. The secret is never compared byte by byte against stored secrets."""
        digest = hash_key(raw_key)
        with self._tx() as con:
            row = con.execute(
                "SELECT id, label, created_at, balance_micro, key_hash FROM keys"
                " WHERE key_hash = ? AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
        if row is None or not hmac.compare_digest(str(row[4]), digest):
            return None
        return KeyRow(int(row[0]), str(row[1]), int(row[2]), int(row[3]))

    def get_key(self, key_id: int) -> KeyRow | None:
        with self._tx() as con:
            row = con.execute(
                "SELECT id, label, created_at, balance_micro FROM keys WHERE id = ?", (key_id,)
            ).fetchone()
        return None if row is None else KeyRow(int(row[0]), str(row[1]), int(row[2]), int(row[3]))

    def list_keys(self) -> list[tuple[KeyRow, bool]]:
        with self._tx() as con:
            rows = con.execute(
                "SELECT id, label, created_at, balance_micro, revoked_at FROM keys ORDER BY id"
            ).fetchall()
        return [(KeyRow(int(r[0]), str(r[1]), int(r[2]), int(r[3])), r[4] is not None) for r in rows]

    def revoke_key(self, key_id: int) -> bool:
        with self._tx() as con:
            cursor = con.execute(
                "UPDATE keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (self.now(), key_id)
            )
            return cursor.rowcount == 1

    # ---- ledger ------------------------------------------------------------------------

    def credit(self, key_id: int, amount_micro: int, reference: str) -> int:
        """Adds credit and returns the new balance. Raises KeyError for an unknown key."""
        if amount_micro <= 0:
            raise ValueError("credit must be a positive integer of micro-dollars")
        with self._tx() as con:
            cursor = con.execute(
                "UPDATE keys SET balance_micro = balance_micro + ? WHERE id = ?", (amount_micro, key_id)
            )
            if cursor.rowcount != 1:
                raise KeyError(key_id)
            con.execute(
                "INSERT INTO ledger (key_id, kind, amount_micro, reference, created_at) VALUES (?, 'credit', ?, ?, ?)",
                (key_id, amount_micro, reference, self.now()),
            )
            row = con.execute("SELECT balance_micro FROM keys WHERE id = ?", (key_id,)).fetchone()
        return int(row[0])

    def debit(self, key_id: int, amount_micro: int, reference: str) -> bool:
        """Takes `amount_micro` if the balance covers it, in one transaction. False (nothing changed) if not."""
        if amount_micro <= 0:
            raise ValueError("debit must be a positive integer of micro-dollars")
        with self._tx() as con:
            cursor = con.execute(
                "UPDATE keys SET balance_micro = balance_micro - ? WHERE id = ? AND balance_micro >= ?",
                (amount_micro, key_id, amount_micro),
            )
            if cursor.rowcount != 1:
                return False
            con.execute(
                "INSERT INTO ledger (key_id, kind, amount_micro, reference, created_at) VALUES (?, 'debit', ?, ?, ?)",
                (key_id, -amount_micro, reference, self.now()),
            )
        return True

    def balance(self, key_id: int) -> int:
        row = self.get_key(key_id)
        if row is None:
            raise KeyError(key_id)
        return row.balance_micro

    def ledger_entries(self, key_id: int) -> list[tuple[str, int, str]]:
        """(kind, signed amount, reference), oldest first."""
        with self._tx() as con:
            rows = con.execute(
                "SELECT kind, amount_micro, reference FROM ledger WHERE key_id = ? ORDER BY id", (key_id,)
            ).fetchall()
        return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]

    def usage(self, key_id: int) -> dict[str, Any]:
        with self._tx() as con:
            credited, debited, baselines = con.execute(
                "SELECT COALESCE(SUM(CASE WHEN kind = 'credit' THEN amount_micro END), 0),"
                " COALESCE(-SUM(CASE WHEN kind = 'debit' THEN amount_micro END), 0),"
                " COALESCE(-SUM(CASE WHEN kind = 'debit' AND reference LIKE 'baseline:%' THEN amount_micro END), 0)"
                " FROM ledger WHERE key_id = ?",
                (key_id,),
            ).fetchone()
            by_status = con.execute(
                "SELECT status, COUNT(*) FROM receipts WHERE key_id = ? GROUP BY status", (key_id,)
            ).fetchall()
        counts = {"agreed": 0, "resolved": 0, "no_answer": 0} | {str(s): int(n) for s, n in by_status}
        return {
            "answers": sum(counts.values()),
            "by_status": counts,
            "credited_total": int(credited),
            "charged_total": int(debited),
            "baseline_charged_total": int(baselines),
        }

    # ---- receipts ----------------------------------------------------------------------

    def save_receipt(
        self, receipt_id: str, key_id: int | None, status: str, charged_micro: int, body: dict[str, Any]
    ) -> None:
        with self._tx() as con:
            con.execute(
                "INSERT INTO receipts (id, key_id, status, charged_micro, created_at, body) VALUES (?, ?, ?, ?, ?, ?)",
                (receipt_id, key_id, status, charged_micro, self.now(), json.dumps(body)),
            )

    def get_receipt(self, receipt_id: str) -> tuple[int | None, dict[str, Any]] | None:
        """(owning key id or None for a trial run, stored body)."""
        with self._tx() as con:
            row = con.execute("SELECT key_id, body, created_at FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if row is None:
            return None
        body: dict[str, Any] = json.loads(row[1])
        body["created_at"] = int(row[2])
        return (None if row[0] is None else int(row[0])), body

    # ---- evaluations -------------------------------------------------------------------

    def create_evaluation(self, evaluation_id: str, key_id: int | None, items_total: int) -> None:
        with self._tx() as con:
            con.execute(
                "INSERT INTO evaluations (id, key_id, status, items_total, created_at) VALUES (?, ?, 'queued', ?, ?)",
                (evaluation_id, key_id, items_total, self.now()),
            )

    def update_evaluation(
        self,
        evaluation_id: str,
        *,
        status: str,
        items_done: int,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        finished = self.now() if status in ("done", "failed") else None
        with self._tx() as con:
            con.execute(
                "UPDATE evaluations SET status = ?, items_done = ?, result = COALESCE(?, result), error = ?,"
                " finished_at = ? WHERE id = ?",
                (status, items_done, None if result is None else json.dumps(result), error, finished, evaluation_id),
            )

    def get_evaluation(self, evaluation_id: str) -> EvaluationRow | None:
        with self._tx() as con:
            row = con.execute(
                "SELECT id, key_id, status, items_total, items_done, created_at, finished_at, result, error"
                " FROM evaluations WHERE id = ?",
                (evaluation_id,),
            ).fetchone()
        if row is None:
            return None
        return EvaluationRow(
            id=str(row[0]), key_id=None if row[1] is None else int(row[1]), status=str(row[2]),
            items_total=int(row[3]), items_done=int(row[4]), created_at=int(row[5]),
            finished_at=None if row[6] is None else int(row[6]),
            result=None if row[7] is None else json.loads(row[7]), error=None if row[8] is None else str(row[8]),
        )  # fmt: skip

    def fail_interrupted_evaluations(self) -> int:
        """Evaluations run in process memory; any still open at startup died with the previous process."""
        with self._tx() as con:
            cursor = con.execute(
                "UPDATE evaluations SET status = 'failed', error = 'interrupted by a restart', finished_at = ?"
                " WHERE status IN ('queued', 'running')",
                (self.now(),),
            )
            return cursor.rowcount

    # ---- fixed-window counters ---------------------------------------------------------

    def window_count(self, scope: str, subject: str, window_seconds: int) -> int:
        start = self.now() // window_seconds * window_seconds
        with self._tx() as con:
            row = con.execute(
                "SELECT count FROM windows WHERE scope = ? AND subject = ? AND window_start = ?",
                (scope, subject, start),
            ).fetchone()
        return 0 if row is None else int(row[0])

    def window_hit(self, scope: str, subject: str, window_seconds: int, limit: int, amount: int = 1) -> bool:
        """Counts `amount` events in the current fixed window unless that would exceed `limit`. True if counted."""
        now = self.now()
        start = now // window_seconds * window_seconds
        with self._tx() as con:
            con.execute("DELETE FROM windows WHERE window_start < ?", (now - 2 * DAY,))
            row = con.execute(
                "SELECT count FROM windows WHERE scope = ? AND subject = ? AND window_start = ?",
                (scope, subject, start),
            ).fetchone()
            if amount <= 0 or (0 if row is None else int(row[0])) + amount > limit:
                return False
            con.execute(
                "INSERT INTO windows (scope, subject, window_start, count) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (scope, subject, window_start) DO UPDATE SET count = count + excluded.count",
                (scope, subject, start, amount),
            )
        return True

    # ---- selection training, one row per key ---------------------------------------------

    def train_record(
        self,
        key_id: int,
        task_class: str,
        pair: tuple[str, str],
        agreed: bool,
        outcomes: Sequence[tuple[str, bool]],
        daily_cap: int,
    ) -> bool:
        """Adds one job of `key_id` to the selection statistics, unless the key has reached `daily_cap`
        jobs for this class today. `outcomes` are (provider, passed) for the providers that got an
        outcome record. All or nothing; returns whether it counted."""
        first, second = sorted(pair)
        day = self.today()
        with self._tx() as con:
            row = con.execute(
                "SELECT jobs FROM train_days WHERE key_id = ? AND task_class = ? AND day = ?", (key_id, task_class, day)
            ).fetchone()
            if (0 if row is None else int(row[0])) >= daily_cap:
                return False
            con.execute(
                "INSERT INTO train_days (key_id, task_class, day, jobs) VALUES (?, ?, ?, 1)"
                " ON CONFLICT (key_id, task_class, day) DO UPDATE SET jobs = jobs + 1",
                (key_id, task_class, day),
            )
            con.execute(
                "INSERT INTO train_pairs (key_id, task_class, first, second, jobs, agreed) VALUES (?, ?, ?, ?, 1, ?)"
                " ON CONFLICT (key_id, task_class, first, second)"
                " DO UPDATE SET jobs = jobs + 1, agreed = agreed + excluded.agreed",
                (key_id, task_class, first, second, int(agreed)),
            )
            for provider, passed in outcomes:
                con.execute(
                    "INSERT INTO train_providers (key_id, task_class, provider, jobs, passes) VALUES (?, ?, ?, 1, ?)"
                    " ON CONFLICT (key_id, task_class, provider)"
                    " DO UPDATE SET jobs = jobs + 1, passes = passes + excluded.passes",
                    (key_id, task_class, provider, int(passed)),
                )
        return True

    def train_rows(self, task_class: str) -> tuple[list[tuple[str, str, int, int]], list[tuple[str, int, int]]]:
        """Every key's rows for a class: (first, second, jobs, agreed) and (provider, jobs, passes)."""
        with self._tx() as con:
            pairs = con.execute(
                "SELECT first, second, jobs, agreed FROM train_pairs WHERE task_class = ?"
                " ORDER BY key_id, first, second",
                (task_class,),
            ).fetchall()
            providers = con.execute(
                "SELECT provider, jobs, passes FROM train_providers WHERE task_class = ? ORDER BY key_id, provider",
                (task_class,),
            ).fetchall()
        return (
            [(str(r[0]), str(r[1]), int(r[2]), int(r[3])) for r in pairs],
            [(str(r[0]), int(r[1]), int(r[2])) for r in providers],
        )

    def train_dump(self) -> list[tuple[Any, ...]]:
        """Every training row, for tests and inspection."""
        with self._tx() as con:
            out: list[tuple[Any, ...]] = []
            for table in ("train_pairs", "train_providers", "train_days"):
                out += [(table, *row) for row in con.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4")]
        return out

    # ---- model spend -------------------------------------------------------------------

    def spend_today(self, bucket: str) -> int:
        with self._tx() as con:
            row = con.execute("SELECT nano FROM spend WHERE day = ? AND bucket = ?", (self.today(), bucket)).fetchone()
        return 0 if row is None else int(row[0])

    def spend_add(self, bucket: str, nano: int) -> None:
        if nano <= 0:
            return
        with self._tx() as con:
            con.execute(
                "INSERT INTO spend (day, bucket, nano) VALUES (?, ?, ?)"
                " ON CONFLICT (day, bucket) DO UPDATE SET nano = nano + excluded.nano",
                (self.today(), bucket, nano),
            )
