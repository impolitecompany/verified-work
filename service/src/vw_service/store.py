"""Storage: API keys (hash only), the credit ledger, receipts, evaluations, rate windows, spend, and
the per-key evidence that trains provider selection.

Every statement is written once, in SQL that SQLite and Postgres both accept; `db.py` supplies the
engine. Safe to call from any thread. Money is integer micro-dollars; model spend is integer
nano-dollars. No prompt text is stored anywhere.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .db import Connection, Database, open_database

KEY_PREFIX = "vwk_"
DAY = 86_400

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    id {serial},
    key_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    revoked_at BIGINT,
    balance_micro BIGINT NOT NULL DEFAULT 0 CHECK (balance_micro >= 0)
);
CREATE TABLE IF NOT EXISTS ledger (
    id {serial},
    key_id BIGINT NOT NULL REFERENCES keys(id),
    kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')),
    amount_micro BIGINT NOT NULL,
    reference TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    CHECK ((kind = 'credit' AND amount_micro > 0) OR (kind = 'debit' AND amount_micro < 0))
);
CREATE INDEX IF NOT EXISTS ledger_key ON ledger(key_id);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY,
    key_id BIGINT REFERENCES keys(id),
    status TEXT NOT NULL,
    charged_micro BIGINT NOT NULL,
    created_at BIGINT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS receipts_key ON receipts(key_id);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    key_id BIGINT REFERENCES keys(id),
    status TEXT NOT NULL,
    items_total BIGINT NOT NULL,
    items_done BIGINT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    finished_at BIGINT,
    result TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS windows (
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    window_start BIGINT NOT NULL,
    count BIGINT NOT NULL,
    PRIMARY KEY (scope, subject, window_start)
);
CREATE TABLE IF NOT EXISTS evidence_pairs (
    key_id BIGINT NOT NULL REFERENCES keys(id),
    task_class TEXT NOT NULL,
    day BIGINT NOT NULL,
    provider_a TEXT NOT NULL,
    provider_b TEXT NOT NULL,
    jobs BIGINT NOT NULL,
    agreed BIGINT NOT NULL,
    PRIMARY KEY (key_id, task_class, day, provider_a, provider_b)
);
CREATE TABLE IF NOT EXISTS evidence_providers (
    key_id BIGINT NOT NULL REFERENCES keys(id),
    task_class TEXT NOT NULL,
    day BIGINT NOT NULL,
    provider TEXT NOT NULL,
    jobs BIGINT NOT NULL,
    passes BIGINT NOT NULL,
    PRIMARY KEY (key_id, task_class, day, provider)
);
CREATE TABLE IF NOT EXISTS evidence_days (
    key_id BIGINT NOT NULL REFERENCES keys(id),
    task_class TEXT NOT NULL,
    day BIGINT NOT NULL,
    jobs BIGINT NOT NULL,
    PRIMARY KEY (key_id, task_class, day)
);
CREATE TABLE IF NOT EXISTS spend (
    day TEXT NOT NULL,
    bucket TEXT NOT NULL,
    nano BIGINT NOT NULL,
    PRIMARY KEY (day, bucket)
);
"""
EVIDENCE_TABLES = ("evidence_pairs", "evidence_providers", "evidence_days")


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
    """`database` is a `Database`, or a target string for `open_database` (a SQLite path or a URL)."""

    def __init__(self, database: Database | str, clock: Callable[[], float] = time.time) -> None:
        self._db = open_database(database) if isinstance(database, str) else database
        self.kind = self._db.kind
        self._clock = clock
        with self._db.begin(True) as con:
            for statement in SCHEMA.format(serial=self._db.serial).split(";"):
                if statement.strip():
                    con.execute(statement)

    @property
    def database(self) -> Database:
        """The engine, for the other stores that live in the same database."""
        return self._db

    def now(self) -> int:
        return int(self._clock())

    def today(self) -> str:
        return datetime.fromtimestamp(self._clock(), UTC).strftime("%Y-%m-%d")

    def day_number(self) -> int:
        """Whole UTC days since 1970-01-01. Training evidence is bucketed by this."""
        return self.now() // DAY

    def ping(self) -> bool:
        """Whether the database answers."""
        try:
            with self._db.begin(False) as con:
                return con.execute("SELECT 1").fetchone() is not None
        except Exception:  # noqa: BLE001 - any failure means "not reachable"
            return False

    # ---- keys --------------------------------------------------------------------------

    def create_key(self, label: str) -> tuple[int, str]:
        """Returns (key id, raw key). The raw key is shown once and never stored; only its SHA-256 is."""
        raw_key = KEY_PREFIX + secrets.token_urlsafe(32)
        with self._db.begin(True) as con:
            row = con.execute(
                "INSERT INTO keys (key_hash, label, created_at) VALUES (?, ?, ?) RETURNING id",
                (hash_key(raw_key), label, self.now()),
            ).fetchone()
        return int(row[0]), raw_key

    def find_key(self, raw_key: str) -> KeyRow | None:
        """Lookup by hash. The secret is never compared byte by byte against stored secrets."""
        digest = hash_key(raw_key)
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT id, label, created_at, balance_micro, key_hash FROM keys"
                " WHERE key_hash = ? AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
        if row is None or not hmac.compare_digest(str(row[4]), digest):
            return None
        return KeyRow(int(row[0]), str(row[1]), int(row[2]), int(row[3]))

    def get_key(self, key_id: int) -> KeyRow | None:
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT id, label, created_at, balance_micro FROM keys WHERE id = ?", (key_id,)
            ).fetchone()
        return None if row is None else KeyRow(int(row[0]), str(row[1]), int(row[2]), int(row[3]))

    def list_keys(self) -> list[tuple[KeyRow, bool]]:
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT id, label, created_at, balance_micro, revoked_at FROM keys ORDER BY id"
            ).fetchall()
        return [(KeyRow(int(r[0]), str(r[1]), int(r[2]), int(r[3])), r[4] is not None) for r in rows]

    def revoke_key(self, key_id: int) -> bool:
        with self._db.begin(True) as con:
            cursor = con.execute(
                "UPDATE keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (self.now(), key_id)
            )
            return cursor.rowcount == 1

    # ---- ledger ------------------------------------------------------------------------

    def credit(self, key_id: int, amount_micro: int, reference: str) -> int:
        """Adds credit and returns the new balance. Raises KeyError for an unknown key."""
        with self._db.begin(True) as con:
            self.credit_in(con, key_id, amount_micro, reference)
            row = con.execute("SELECT balance_micro FROM keys WHERE id = ?", (key_id,)).fetchone()
        return int(row[0])

    def credit_in(self, con: Connection, key_id: int, amount_micro: int, reference: str) -> None:
        """`credit` inside a transaction the caller holds, so that the credit and whatever it belongs to
        (a job marked rejected, say) are written together or not at all."""
        if amount_micro <= 0:
            raise ValueError("credit must be a positive integer of micro-dollars")
        cursor = con.execute("UPDATE keys SET balance_micro = balance_micro + ? WHERE id = ?", (amount_micro, key_id))
        if cursor.rowcount != 1:
            raise KeyError(key_id)
        con.execute(
            "INSERT INTO ledger (key_id, kind, amount_micro, reference, created_at) VALUES (?, 'credit', ?, ?, ?)",
            (key_id, amount_micro, reference, self.now()),
        )

    def debit(self, key_id: int, amount_micro: int, reference: str) -> bool:
        """Takes `amount_micro` if the balance covers it, in one transaction. False (nothing changed) if not."""
        if amount_micro <= 0:
            raise ValueError("debit must be a positive integer of micro-dollars")
        with self._db.begin(True) as con:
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
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT kind, amount_micro, reference FROM ledger WHERE key_id = ? ORDER BY id", (key_id,)
            ).fetchall()
        return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]

    def usage(self, key_id: int) -> dict[str, Any]:
        with self._db.begin(False) as con:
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
        with self._db.begin(True) as con:
            con.execute(
                "INSERT INTO receipts (id, key_id, status, charged_micro, created_at, body) VALUES (?, ?, ?, ?, ?, ?)",
                (receipt_id, key_id, status, charged_micro, self.now(), json.dumps(body)),
            )

    def get_receipt(self, receipt_id: str) -> tuple[int | None, dict[str, Any]] | None:
        """(owning key id or None for a trial run, stored body)."""
        with self._db.begin(False) as con:
            row = con.execute("SELECT key_id, body, created_at FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if row is None:
            return None
        body: dict[str, Any] = json.loads(row[1])
        body["created_at"] = int(row[2])
        return (None if row[0] is None else int(row[0])), body

    # ---- evaluations -------------------------------------------------------------------

    def create_evaluation(self, evaluation_id: str, key_id: int | None, items_total: int) -> None:
        with self._db.begin(True) as con:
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
        with self._db.begin(True) as con:
            con.execute(
                "UPDATE evaluations SET status = ?, items_done = ?, result = COALESCE(?, result), error = ?,"
                " finished_at = ? WHERE id = ?",
                (status, items_done, None if result is None else json.dumps(result), error, finished, evaluation_id),
            )

    def get_evaluation(self, evaluation_id: str) -> EvaluationRow | None:
        with self._db.begin(False) as con:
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
        with self._db.begin(True) as con:
            cursor = con.execute(
                "UPDATE evaluations SET status = 'failed', error = 'interrupted by a restart', finished_at = ?"
                " WHERE status IN ('queued', 'running')",
                (self.now(),),
            )
            return cursor.rowcount

    # ---- fixed-window counters ---------------------------------------------------------

    def window_count(self, scope: str, subject: str, window_seconds: int) -> int:
        start = self.now() // window_seconds * window_seconds
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT count FROM windows WHERE scope = ? AND subject = ? AND window_start = ?",
                (scope, subject, start),
            ).fetchone()
        return 0 if row is None else int(row[0])

    def window_hit(self, scope: str, subject: str, window_seconds: int, limit: int, amount: int = 1) -> bool:
        """Counts `amount` events in the current fixed window unless that would exceed `limit`. True if counted."""
        now = self.now()
        start = now // window_seconds * window_seconds
        with self._db.begin(True) as con:
            con.execute("DELETE FROM windows WHERE window_start < ?", (now - 2 * DAY,))
            row = con.execute(
                "SELECT count FROM windows WHERE scope = ? AND subject = ? AND window_start = ?",
                (scope, subject, start),
            ).fetchone()
            if amount <= 0 or (0 if row is None else int(row[0])) + amount > limit:
                return False
            con.execute(
                "INSERT INTO windows (scope, subject, window_start, count) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (scope, subject, window_start) DO UPDATE SET count = windows.count + excluded.count",
                (scope, subject, start, amount),
            )
        return True

    # ---- selection training: one row per key, task class and UTC day ----------------------

    def train_record(
        self,
        key_id: int,
        task_class: str,
        pair: tuple[str, str],
        agreed: bool,
        outcomes: Sequence[tuple[str, bool]],
        *,
        daily_cap: int,
        window_cap: int,
        window_days: int,
    ) -> bool:
        """Adds one job of `key_id` to the selection evidence, unless the key has already contributed
        `daily_cap` jobs to this class today or `window_cap` jobs within the last `window_days` days.
        `outcomes` are (provider, passed) for the providers that got an outcome record. Evidence older
        than the window is deleted here. All or nothing; returns whether it counted."""
        first, second = sorted(pair)
        day = self.day_number()
        oldest = day - window_days + 1  # the first day still inside the window
        with self._db.begin(True) as con:
            today, in_window = con.execute(
                "SELECT COALESCE(SUM(CASE WHEN day = ? THEN jobs END), 0), COALESCE(SUM(jobs), 0)"
                " FROM evidence_days WHERE key_id = ? AND task_class = ? AND day >= ?",
                (day, key_id, task_class, oldest),
            ).fetchone()
            if int(today) >= daily_cap or int(in_window) >= window_cap:
                return False
            for table in EVIDENCE_TABLES:
                con.execute(f"DELETE FROM {table} WHERE day < ?", (oldest,))
            con.execute(
                "INSERT INTO evidence_days (key_id, task_class, day, jobs) VALUES (?, ?, ?, 1)"
                " ON CONFLICT (key_id, task_class, day) DO UPDATE SET jobs = evidence_days.jobs + 1",
                (key_id, task_class, day),
            )
            con.execute(
                "INSERT INTO evidence_pairs (key_id, task_class, day, provider_a, provider_b, jobs, agreed)"
                " VALUES (?, ?, ?, ?, ?, 1, ?)"
                " ON CONFLICT (key_id, task_class, day, provider_a, provider_b)"
                " DO UPDATE SET jobs = evidence_pairs.jobs + 1, agreed = evidence_pairs.agreed + excluded.agreed",
                (key_id, task_class, day, first, second, int(agreed)),
            )
            for provider, passed in outcomes:
                con.execute(
                    "INSERT INTO evidence_providers (key_id, task_class, day, provider, jobs, passes)"
                    " VALUES (?, ?, ?, ?, 1, ?)"
                    " ON CONFLICT (key_id, task_class, day, provider) DO UPDATE"
                    " SET jobs = evidence_providers.jobs + 1, passes = evidence_providers.passes + excluded.passes",
                    (key_id, task_class, day, provider, int(passed)),
                )
        return True

    def train_rows(
        self, task_class: str, window_days: int
    ) -> tuple[list[tuple[int, str, str, int, int]], list[tuple[int, str, int, int]]]:
        """Each active key's evidence for a class within the last `window_days` days:
        (key id, provider a, provider b, jobs, agreed) and (key id, provider, jobs, passes).
        A revoked key's rows are left out, so revoking a key removes its influence at once."""
        oldest = self.day_number() - window_days + 1
        with self._db.begin(False) as con:
            pairs = con.execute(
                "SELECT e.key_id, e.provider_a, e.provider_b, SUM(e.jobs), SUM(e.agreed)"
                " FROM evidence_pairs e JOIN keys k ON k.id = e.key_id"
                " WHERE e.task_class = ? AND e.day >= ? AND k.revoked_at IS NULL"
                " GROUP BY e.key_id, e.provider_a, e.provider_b ORDER BY e.key_id, e.provider_a, e.provider_b",
                (task_class, oldest),
            ).fetchall()
            providers = con.execute(
                "SELECT e.key_id, e.provider, SUM(e.jobs), SUM(e.passes)"
                " FROM evidence_providers e JOIN keys k ON k.id = e.key_id"
                " WHERE e.task_class = ? AND e.day >= ? AND k.revoked_at IS NULL"
                " GROUP BY e.key_id, e.provider ORDER BY e.key_id, e.provider",
                (task_class, oldest),
            ).fetchall()
        return (
            [(int(r[0]), str(r[1]), str(r[2]), int(r[3]), int(r[4])) for r in pairs],
            [(int(r[0]), str(r[1]), int(r[2]), int(r[3])) for r in providers],
        )

    def train_dump(self) -> list[tuple[Any, ...]]:
        """Every stored evidence row (revoked keys and all), for tests and inspection."""
        with self._db.begin(False) as con:
            out: list[tuple[Any, ...]] = []
            for table in EVIDENCE_TABLES:
                rows = con.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3, 4").fetchall()
                out += [(table, *row) for row in rows]
        return out

    # ---- model spend -------------------------------------------------------------------

    def spend_today(self, bucket: str) -> int:
        with self._db.begin(False) as con:
            row = con.execute("SELECT nano FROM spend WHERE day = ? AND bucket = ?", (self.today(), bucket)).fetchone()
        return 0 if row is None else int(row[0])

    def spend_add(self, bucket: str, nano: int) -> None:
        if nano <= 0:
            return
        with self._db.begin(True) as con:
            con.execute(
                "INSERT INTO spend (day, bucket, nano) VALUES (?, ?, ?)"
                " ON CONFLICT (day, bucket) DO UPDATE SET nano = spend.nano + excluded.nano",
                (self.today(), bucket, nano),
            )
