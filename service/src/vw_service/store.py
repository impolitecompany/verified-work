"""Storage: API keys (hash only), the credit ledger, receipts, evaluations, rate windows, spend, and
the per-key evidence that trains provider selection.

Every statement is written once, in SQL that SQLite and Postgres both accept; `db.py` supplies the
engine. Safe to call from any thread. Money is integer micro-dollars; model spend is integer
nano-dollars. No prompt text is stored anywhere.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .db import Connection, Database, add_missing_columns, open_database

KEY_PREFIX = "vwk_"
DAY = 86_400
MONTH = -1  # as a window length: the calendar month, UTC, so a monthly allowance resets on the 1st


def window_bounds(now: int, window_seconds: int) -> tuple[int, int]:
    """(start, end) of the window holding `now`: fixed windows of `window_seconds`, or the UTC
    calendar month for `MONTH`."""
    if window_seconds != MONTH:
        start = now // window_seconds * window_seconds
        return start, start + window_seconds
    day = datetime.fromtimestamp(now, UTC)
    first = datetime(day.year, day.month, 1, tzinfo=UTC)
    following = datetime(day.year + day.month // 12, day.month % 12 + 1, 1, tzinfo=UTC)
    return int(first.timestamp()), int(following.timestamp())


def trial_left(runs_left: int) -> dict[str, int]:
    """The `trial` part of a trial run's response. `runs_left_today` is the old name of the same number,
    kept so clients written when the allowance was daily keep working."""
    return {"runs_left_this_month": runs_left, "runs_left_today": runs_left}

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
CREATE TABLE IF NOT EXISTS accounts (
    id {serial},
    email_key TEXT NOT NULL,
    address_key TEXT UNIQUE,
    contact TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    wallet_key_id BIGINT,
    last_grant_micro BIGINT NOT NULL DEFAULT 0,
    low_notified_at BIGINT,
    exhausted_notified_at BIGINT
)
"""
EVIDENCE_TABLES = ("evidence_pairs", "evidence_providers", "evidence_days")
# Columns added after the tables first shipped; added at startup to a database that lacks them. Append only.
MIGRATIONS = (
    # The account a key belongs to (NULL: a key the operator made with the admin CLI, its own wallet).
    ("keys", "account_id", "BIGINT"),
    # The part of balance_micro that is trial credit. Always 0 <= trial_micro <= balance_micro.
    ("keys", "trial_micro", "BIGINT NOT NULL DEFAULT 0"),
    # Credits: 'trial' (a trial grant), 'paid' (credit bought), NULL (money given back: a release or refund).
    ("ledger", "funding", "TEXT"),
    # The signed part of the entry that moved trial credit.
    ("ledger", "trial_micro", "BIGINT NOT NULL DEFAULT 0"),
    # A credit that gives back (part of) an earlier debit names that debit's reference here.
    ("ledger", "source", "TEXT"),
    # The account's exact address (domain lower-cased), hashed: what sign-in and verification look accounts up
    # by. `email_key` (the address normalised) is only for the one-trial-per-address check.
    ("accounts", "address_key", "TEXT"),
    # Terms of a wallet, read through every key that spends from it. `price_micro`: the price of each job and
    # shadow job in every class (NULL: the standard prices). `operator`: the operator's own money (demo,
    # measurement), never counted as customer traffic. `source`: where the account came from, for attribution.
    ("keys", "price_micro", "BIGINT"),
    ("keys", "operator", "INTEGER NOT NULL DEFAULT 0"),
    ("keys", "source", "TEXT NOT NULL DEFAULT ''"),
)
TRIAL_SPEND_BUCKET = "trial_credit"  # trial credit spent per UTC day, all accounts together (nano-dollars)
# The same bucket under this `day`: trial credit spent over the deployment's whole life, all accounts together,
# holds included (nano-dollars). Seeded from the ledger the first time it is needed.
LIFETIME_DAY = "lifetime"


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def subject_for_ip(ip: str) -> str:
    """Rate-limit rows hold a hash of the address, not the address. Pseudonymous at best for IPv4.
    One IPv6 caller holds a whole /64, so all of it counts as one."""
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        parsed = None  # "unknown", or a test client's name
    if isinstance(parsed, ipaddress.IPv6Address):
        ip = str(parsed.ipv4_mapped or ipaddress.ip_network((parsed.packed[:8] + bytes(8), 64)))
    return hashlib.sha256(f"ip:{ip}".encode()).hexdigest()[:32]


@dataclass(frozen=True)
class KeyRow:
    """`balance_micro` and `trial_micro` are those of the key's wallet: the account's balance for a key that
    belongs to an account (all its keys share one balance), else the key's own."""

    id: int
    label: str
    created_at: int
    balance_micro: int
    account_id: int | None = None
    trial_micro: int = 0
    wallet_id: int = 0
    price_micro: int | None = None  # the wallet's own price for every job, None: the standard prices
    operator: bool = False  # the operator's own wallet: its jobs are never customer traffic
    source: str = ""  # where the account came from

    @property
    def paid_micro(self) -> int:
        return self.balance_micro - self.trial_micro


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
        self.migrated = add_missing_columns(self._db, MIGRATIONS)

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

    def create_key(self, label: str, account_id: int | None = None) -> tuple[int, str]:
        """Returns (key id, raw key). The raw key is shown once and never stored; only its SHA-256 is."""
        with self._db.begin(True) as con:
            return self.create_key_in(con, label, account_id)

    def create_key_in(self, con: Connection, label: str, account_id: int | None = None) -> tuple[int, str]:
        """`create_key` inside a transaction the caller holds."""
        raw_key = KEY_PREFIX + secrets.token_urlsafe(32)
        row = con.execute(
            "INSERT INTO keys (key_hash, label, created_at, account_id) VALUES (?, ?, ?, ?) RETURNING id",
            (hash_key(raw_key), label, self.now(), account_id),
        ).fetchone()
        return int(row[0]), raw_key

    def paid_credit_outstanding(self) -> int:
        """The paid credit that can still be spent, micro-dollars: every wallet's balance less its trial credit.
        The wallet of a revoked key that no account owns is left out, since nothing can spend it."""
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT COALESCE(SUM(w.balance_micro - w.trial_micro), 0) FROM keys w WHERE w.revoked_at IS NULL"
                " OR EXISTS (SELECT 1 FROM accounts a WHERE a.wallet_key_id = w.id)"
            ).fetchone()
        return int(row[0])

    _KEY_COLUMNS = (
        "SELECT k.id, k.label, k.created_at, w.balance_micro, k.account_id, w.trial_micro, w.id, k.key_hash, k.revoked_at,"
        " w.price_micro, w.operator, w.source"
        " FROM keys k LEFT JOIN accounts a ON a.id = k.account_id"
        " JOIN keys w ON w.id = COALESCE(a.wallet_key_id, k.id)"
    )

    @staticmethod
    def _key_row(row: Any) -> KeyRow:
        return KeyRow(
            int(row[0]), str(row[1]), int(row[2]), int(row[3]), None if row[4] is None else int(row[4]), int(row[5]),
            int(row[6]), None if row[9] is None else int(row[9]), bool(row[10]), str(row[11] or ""),
        )  # fmt: skip

    def find_key(self, raw_key: str) -> KeyRow | None:
        """Lookup by hash. The secret is never compared byte by byte against stored secrets."""
        digest = hash_key(raw_key)
        with self._db.begin(False) as con:
            row = con.execute(self._KEY_COLUMNS + " WHERE k.key_hash = ? AND k.revoked_at IS NULL", (digest,)).fetchone()
        if row is None or not hmac.compare_digest(str(row[7]), digest):
            return None
        return self._key_row(row)

    def get_key(self, key_id: int) -> KeyRow | None:
        with self._db.begin(False) as con:
            row = con.execute(self._KEY_COLUMNS + " WHERE k.id = ?", (key_id,)).fetchone()
        return None if row is None else self._key_row(row)

    def list_keys(self, account_id: int | None = None) -> list[tuple[KeyRow, bool]]:
        """Every key (or an account's keys), with whether it is revoked."""
        where, params = ("", ()) if account_id is None else (" WHERE k.account_id = ?", (account_id,))
        with self._db.begin(False) as con:
            rows = con.execute(self._KEY_COLUMNS + where + " ORDER BY k.id", params).fetchall()
        return [(self._key_row(r), r[8] is not None) for r in rows]

    def set_terms(
        self, key_id: int, *, price_micro: int | None | bool = False, operator: bool | None = None, source: str | None = None
    ) -> KeyRow:
        """Sets the terms of the wallet `key_id` spends from (the account's, for a key of an account). Only the
        arguments given change; `price_micro=None` returns the wallet to the standard prices."""
        if price_micro is not False and price_micro is not None and (type(price_micro) is not int or price_micro <= 0):
            raise ValueError("price_micro must be a positive integer (a ledger debit is never zero)")
        if source is not None and (len(source) > 80 or any(ord(c) < 32 for c in source)):
            raise ValueError("source must be at most 80 printable characters")
        with self._db.begin(True) as con:
            wallet = self.wallet_in(con, key_id)
            if price_micro is not False:
                con.execute("UPDATE keys SET price_micro = ? WHERE id = ?", (price_micro, wallet))
            if operator is not None:
                con.execute("UPDATE keys SET operator = ? WHERE id = ?", (int(operator), wallet))
            if source is not None:
                con.execute("UPDATE keys SET source = ? WHERE id = ?", (source.strip(), wallet))
        row = self.get_key(key_id)
        assert row is not None
        return row

    def revoke_key(self, key_id: int) -> bool:
        with self._db.begin(True) as con:
            cursor = con.execute(
                "UPDATE keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (self.now(), key_id)
            )
            return cursor.rowcount == 1

    def account_key_ids(self, key_id: int) -> list[int]:
        """Every key of the account `key_id` belongs to (revoked ones too); just `key_id` for a key of no account."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT o.id FROM keys k JOIN keys o ON o.account_id = k.account_id WHERE k.id = ? AND k.account_id IS NOT NULL",
                (key_id,),
            ).fetchall()
        return sorted({int(r[0]) for r in rows} | {key_id})

    # ---- ledger ------------------------------------------------------------------------
    #
    # A key's money lives in its wallet: the account's wallet key for a key of an account, else the key itself.
    # Every ledger row is written against the wallet. Trial credit is tracked as a part of the balance
    # (`keys.trial_micro`) and spent first; a credit that gives back an earlier debit (`source`) restores the
    # trial part that debit took, so a released hold returns trial credit as trial credit.

    def wallet_in(self, con: Connection, key_id: int) -> int:
        row = con.execute(
            "SELECT COALESCE(a.wallet_key_id, k.id) FROM keys k LEFT JOIN accounts a ON a.id = k.account_id WHERE k.id = ?",
            (key_id,),
        ).fetchone()
        if row is None:
            raise KeyError(key_id)
        return int(row[0])

    def credit(
        self, key_id: int, amount_micro: int, reference: str, *, funding: str | None = None, source: str | None = None
    ) -> int:
        """Adds credit and returns the new balance. Raises KeyError for an unknown key. `funding` is "trial" or
        "paid" for new money and None for money given back; `source` names the debit being given back."""
        with self._db.begin(True) as con:
            wallet = self.credit_in(con, key_id, amount_micro, reference, funding=funding, source=source)
            row = con.execute("SELECT balance_micro FROM keys WHERE id = ?", (wallet,)).fetchone()
        return int(row[0])

    def credit_in(
        self, con: Connection, key_id: int, amount_micro: int, reference: str, *, funding: str | None = None,
        source: str | None = None,
    ) -> int:  # fmt: skip
        """`credit` inside a transaction the caller holds, so that the credit and whatever it belongs to
        (a job marked rejected, say) are written together or not at all. Returns the wallet's id."""
        if amount_micro <= 0:
            raise ValueError("credit must be a positive integer of micro-dollars")
        if funding not in (None, "trial", "paid"):
            raise ValueError("funding must be 'trial', 'paid' or None")
        wallet = self.wallet_in(con, key_id)
        trial = amount_micro if funding == "trial" else 0
        if source is not None and funding is None:
            taken, given = con.execute(
                "SELECT COALESCE(-SUM(CASE WHEN kind = 'debit' AND reference = ? THEN trial_micro END), 0),"
                " COALESCE(SUM(CASE WHEN kind = 'credit' AND source = ? THEN trial_micro END), 0)"
                " FROM ledger WHERE key_id = ?",
                (source, source, wallet),
            ).fetchone()
            trial = max(0, min(amount_micro, int(taken) - int(given)))
            if trial:
                # Trial credit given back was never really spent, today or at all.
                self.trial_spent_total_in(con)
                for day in (self.today(), LIFETIME_DAY):
                    con.execute(
                        "UPDATE spend SET nano = CASE WHEN nano > ? THEN nano - ? ELSE 0 END WHERE day = ? AND bucket = ?",
                        (trial * 1000, trial * 1000, day, TRIAL_SPEND_BUCKET),
                    )
        cursor = con.execute(
            "UPDATE keys SET balance_micro = balance_micro + ?, trial_micro = trial_micro + ? WHERE id = ?",
            (amount_micro, trial, wallet),
        )
        if cursor.rowcount != 1:
            raise KeyError(key_id)
        con.execute(
            "INSERT INTO ledger (key_id, kind, amount_micro, reference, created_at, funding, trial_micro, source)"
            " VALUES (?, 'credit', ?, ?, ?, ?, ?, ?)",
            (wallet, amount_micro, reference, self.now(), funding, trial, source),
        )
        if funding is not None:
            # New money: the credit notices start over, measured against this grant.
            con.execute(
                "UPDATE accounts SET last_grant_micro = ?, low_notified_at = NULL, exhausted_notified_at = NULL"
                " WHERE wallet_key_id = ?",
                (amount_micro, wallet),
            )
        return wallet

    def trial_spent_total_in(self, con: Connection) -> int:
        """Trial credit spent over the deployment's life, all wallets together, holds included, in micro-dollars.
        The counter is seeded from the ledger the first time (every trial part debited, less every trial part
        given back), so trial credit spent before the counter existed counts too."""
        row = con.execute("SELECT nano FROM spend WHERE day = ? AND bucket = ?", (LIFETIME_DAY, TRIAL_SPEND_BUCKET)).fetchone()
        if row is not None:
            return int(row[0]) // 1000
        taken, given = con.execute(
            "SELECT COALESCE(-SUM(CASE WHEN kind = 'debit' THEN trial_micro END), 0),"
            " COALESCE(SUM(CASE WHEN kind = 'credit' AND funding IS NULL AND source IS NOT NULL THEN trial_micro END), 0)"
            " FROM ledger"
        ).fetchone()
        spent = max(0, int(taken) - int(given))
        con.execute("INSERT INTO spend (day, bucket, nano) VALUES (?, ?, ?)", (LIFETIME_DAY, TRIAL_SPEND_BUCKET, spent * 1000))
        return spent

    def trial_spend_left(self, daily_cap_micro: int | None, total_cap_micro: int | None) -> tuple[int | None, int | None]:
        """(trial credit that may still be spent today, over the deployment's life); None where there is no cap."""
        with self._db.begin(True) as con:
            spent = con.execute(
                "SELECT nano FROM spend WHERE day = ? AND bucket = ?", (self.today(), TRIAL_SPEND_BUCKET)
            ).fetchone()
            daily = None if daily_cap_micro is None else max(0, daily_cap_micro - (0 if spent is None else int(spent[0]) // 1000))
            total = None if total_cap_micro is None else max(0, total_cap_micro - self.trial_spent_total_in(con))
        return daily, total

    def debit(
        self, key_id: int, amount_micro: int, reference: str, *, trial_daily_cap_micro: int | None = None,
        trial_total_cap_micro: int | None = None,
    ) -> bool:  # fmt: skip
        """Takes `amount_micro` if the balance covers it, in one transaction. False (nothing changed) if not.
        Trial credit is spent first; with `trial_daily_cap_micro`, only as much trial credit as is left of that
        cap today (all wallets together) may be spent, with `trial_total_cap_micro` only as much as is left of
        that cap over the deployment's life, and the rest must be paid credit. Both count a hold as spent from
        the moment it is taken until it is given back, so jobs running together cannot pass either cap."""
        with self._db.begin(True) as con:
            return self.debit_in(
                con, key_id, amount_micro, reference, trial_daily_cap_micro=trial_daily_cap_micro,
                trial_total_cap_micro=trial_total_cap_micro,
            ) is not None  # fmt: skip

    def debit_in(
        self, con: Connection, key_id: int, amount_micro: int, reference: str, *, trial_daily_cap_micro: int | None = None,
        trial_total_cap_micro: int | None = None,
    ) -> int | None:  # fmt: skip
        """`debit` inside a transaction the caller holds, so that the debit and the job it pays for are written
        together or not at all. Returns the part taken from trial credit, or None when it is not covered."""
        if amount_micro <= 0:
            raise ValueError("debit must be a positive integer of micro-dollars")
        wallet = self.wallet_in(con, key_id)
        balance, trial = (int(v) for v in con.execute(
            "SELECT balance_micro, trial_micro FROM keys WHERE id = ?", (wallet,)
        ).fetchone())  # fmt: skip
        usable_trial = trial
        if trial_daily_cap_micro is not None:
            spent = con.execute(
                "SELECT nano FROM spend WHERE day = ? AND bucket = ?", (self.today(), TRIAL_SPEND_BUCKET)
            ).fetchone()
            left = trial_daily_cap_micro - (0 if spent is None else int(spent[0]) // 1000)
            usable_trial = max(0, min(usable_trial, left))
        # Read (and seeded) before this debit is in the ledger, so the seed does not count it.
        spent_total = self.trial_spent_total_in(con) if trial > 0 else 0
        if trial_total_cap_micro is not None:
            usable_trial = max(0, min(usable_trial, trial_total_cap_micro - spent_total))
        from_trial = min(usable_trial, amount_micro)
        if balance - trial < amount_micro - from_trial:
            return None
        con.execute(
            "UPDATE keys SET balance_micro = balance_micro - ?, trial_micro = trial_micro - ? WHERE id = ?",
            (amount_micro, from_trial, wallet),
        )
        con.execute(
            "INSERT INTO ledger (key_id, kind, amount_micro, reference, created_at, trial_micro)"
            " VALUES (?, 'debit', ?, ?, ?, ?)",
            (wallet, -amount_micro, reference, self.now(), -from_trial),
        )
        if from_trial:
            for day in (self.today(), LIFETIME_DAY):
                con.execute(
                    "INSERT INTO spend (day, bucket, nano) VALUES (?, ?, ?)"
                    " ON CONFLICT (day, bucket) DO UPDATE SET nano = spend.nano + excluded.nano",
                    (day, TRIAL_SPEND_BUCKET, from_trial * 1000),
                )
        return from_trial

    def balance(self, key_id: int) -> int:
        row = self.get_key(key_id)
        if row is None:
            raise KeyError(key_id)
        return row.balance_micro

    def ledger_entries(self, key_id: int) -> list[tuple[str, int, str]]:
        """(kind, signed amount, reference) of the key's wallet, oldest first."""
        with self._db.begin(False) as con:
            wallet = self.wallet_in(con, key_id)
            rows = con.execute(
                "SELECT kind, amount_micro, reference FROM ledger WHERE key_id = ? ORDER BY id", (wallet,)
            ).fetchall()
        return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]

    def ledger_detail(self, key_id: int) -> list[dict[str, Any]]:
        """Every row of the key's wallet with its funding, trial part and time, oldest first."""
        with self._db.begin(False) as con:
            wallet = self.wallet_in(con, key_id)
            rows = con.execute(
                "SELECT kind, amount_micro, reference, created_at, funding, trial_micro, source FROM ledger"
                " WHERE key_id = ? ORDER BY id",
                (wallet,),
            ).fetchall()
        return [
            {
                "kind": str(r[0]), "amount": int(r[1]), "reference": str(r[2]), "created_at": int(r[3]),
                "funding": None if r[4] is None else str(r[4]), "trial": int(r[5]), "source": None if r[6] is None else str(r[6]),
            }
            for r in rows
        ]  # fmt: skip

    def spent_since(self, key_id: int, since: int) -> tuple[int, int]:
        """(net micro-dollars spent, of which trial) by the key's wallet since `since`: debits less money given back."""
        with self._db.begin(False) as con:
            wallet = self.wallet_in(con, key_id)
            row = con.execute(
                "SELECT COALESCE(-SUM(amount_micro), 0), COALESCE(-SUM(trial_micro), 0) FROM ledger"
                " WHERE key_id = ? AND created_at >= ? AND (kind = 'debit' OR funding IS NULL)"
                " AND reference NOT LIKE 'card_%'",  # money returned to a card is not spending
                (wallet, since),
            ).fetchone()
        return max(0, int(row[0])), max(0, int(row[1]))

    def usage(self, key_id: int) -> dict[str, Any]:
        with self._db.begin(False) as con:
            wallet = self.wallet_in(con, key_id)
            credited, debited, baselines = con.execute(
                "SELECT COALESCE(SUM(CASE WHEN kind = 'credit' THEN amount_micro END), 0),"
                " COALESCE(-SUM(CASE WHEN kind = 'debit' THEN amount_micro END), 0),"
                " COALESCE(-SUM(CASE WHEN kind = 'debit' AND reference LIKE 'baseline:%' THEN amount_micro END), 0)"
                " FROM ledger WHERE key_id = ?",
                (wallet,),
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

    def grants(self, key_id: int) -> dict[str, int]:
        """Credit granted to the key's wallet, trial and paid apart (ledger entry types 'trial' and 'paid')."""
        with self._db.begin(False) as con:
            wallet = self.wallet_in(con, key_id)
            trial, paid = con.execute(
                "SELECT COALESCE(SUM(CASE WHEN funding = 'trial' THEN amount_micro END), 0),"
                " COALESCE(SUM(CASE WHEN funding = 'paid' THEN amount_micro END), 0) FROM ledger WHERE key_id = ?",
                (wallet,),
            ).fetchone()
        return {"trial": int(trial), "paid": int(paid)}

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
        start, _ = window_bounds(self.now(), window_seconds)
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT count FROM windows WHERE scope = ? AND subject = ? AND window_start = ?",
                (scope, subject, start),
            ).fetchone()
        return 0 if row is None else int(row[0])

    def window_hit(self, scope: str, subject: str, window_seconds: int, limit: int, amount: int = 1) -> bool:
        """Counts `amount` events in the current window unless that would exceed `limit`. True if counted.
        `window_seconds` is a fixed length or `MONTH`."""
        now = self.now()
        start, end = window_bounds(now, window_seconds)
        with self._db.begin(True) as con:
            # Old windows of this scope only, kept for at least one window length: a monthly count must
            # not be cleared by the per-minute traffic of another scope.
            cutoff = min(start - (end - start), now - 2 * DAY)
            con.execute("DELETE FROM windows WHERE scope = ? AND window_start < ?", (scope, cutoff))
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
