"""Storage for the provider market: registered providers, jobs and their proofs, upstream payments,
settlement batches. Same database and the same portable SQL as `store.py`.

Amounts are integers in the settlement token's base units. No prompt text is stored.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .db import Database
from .token_vault import TokenCipher, TokenKeyError, is_sealed

ORIGINS = ("third_party", "trial", "operator")
PROVIDER_STATUSES = ("pending", "approved", "suspended")
# queued: a settlement is waiting to be submitted. simulated: it passed simulation and is in an unsigned
# batch an operator has yet to send. settled: the contract (or the in-memory mirror) settled it.
JOB_STATUSES = ("queued", "simulated", "settled", "rejected", "abandoned", "superseded")
WINDOWS = (("24h", 86_400), ("7d", 7 * 86_400), ("all", None))

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_providers (
    address TEXT PRIMARY KEY,
    access_token TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL,
    task_classes TEXT NOT NULL,
    roles TEXT NOT NULL,
    family TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    issued_at BIGINT NOT NULL,
    registered_at BIGINT NOT NULL,
    signature TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS market_jobs (
    job_key TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL,
    position BIGINT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL,
    origin TEXT NOT NULL,
    custody TEXT NOT NULL,
    key_id BIGINT,
    caller TEXT NOT NULL,
    task_class TEXT NOT NULL,
    provider_a TEXT NOT NULL,
    provider_b TEXT NOT NULL,
    trusted TEXT NOT NULL,
    status TEXT NOT NULL,
    outcome TEXT,
    agreed BIGINT NOT NULL DEFAULT 0,
    paid_a BIGINT NOT NULL DEFAULT 0,
    paid_b BIGINT NOT NULL DEFAULT 0,
    paid_trusted BIGINT NOT NULL DEFAULT 0,
    fee BIGINT NOT NULL DEFAULT 0,
    charged BIGINT NOT NULL DEFAULT 0,
    budget BIGINT NOT NULL,
    expiry BIGINT NOT NULL,
    not_before BIGINT NOT NULL DEFAULT 0,
    settle_by BIGINT NOT NULL DEFAULT 0,
    posted BIGINT NOT NULL DEFAULT 0,
    settlement TEXT,
    batch_id BIGINT,
    channel_id TEXT,
    reason TEXT,
    settled_at BIGINT
);
CREATE INDEX IF NOT EXISTS market_jobs_status ON market_jobs(status, not_before);
CREATE INDEX IF NOT EXISTS market_jobs_receipt ON market_jobs(receipt_id);
CREATE TABLE IF NOT EXISTS market_upstream (
    id {serial},
    job_key TEXT NOT NULL,
    provider TEXT NOT NULL,
    service TEXT NOT NULL,
    intent TEXT NOT NULL,
    amount BIGINT NOT NULL,
    currency TEXT NOT NULL,
    reference TEXT NOT NULL,
    confirmed BIGINT NOT NULL,
    origin TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS market_upstream_job ON market_upstream(job_key);
CREATE TABLE IF NOT EXISTS market_batches (
    id {serial},
    created_at BIGINT NOT NULL,
    jobs BIGINT NOT NULL,
    transaction_json TEXT,
    tx_hash TEXT,
    final BIGINT NOT NULL
);
"""


@dataclass(frozen=True)
class ProviderRow:
    address: str
    endpoint: str
    task_classes: tuple[str, ...]
    roles: tuple[str, ...]
    family: str
    kind: str  # "wrapped" (run by the operator around a directory model) or "independent"
    status: str
    issued_at: int
    # The bearer token this provider wants from its relayers. A secret: never returned by the API.
    access_token: str = field(default="", repr=False)


@dataclass(frozen=True)
class QueuedJob:
    job_key: str
    receipt_id: str
    key_id: int | None
    caller: str
    charged: int
    budget: int
    expiry: int
    settlement: dict[str, Any]


# Columns added after the tables first shipped. `CREATE TABLE IF NOT EXISTS` leaves an existing table
# as it is, so each of these is added to a database that lacks it. Only ever append to this list.
MIGRATIONS = (
    ("market_providers", "access_token", "TEXT NOT NULL DEFAULT ''"),
    ("market_jobs", "position", "BIGINT NOT NULL DEFAULT 0"),
    # The time by which a job with a trusted answer must be settled or have that answer posted: the end
    # of the trusted window. 0: no such deadline (only the expiry applies).
    ("market_jobs", "settle_by", "BIGINT NOT NULL DEFAULT 0"),
    # 1 once the trusted answer was put on record (memory backend) or its transaction handed to the operator.
    ("market_jobs", "posted", "BIGINT NOT NULL DEFAULT 0"),
)


class MarketStore:
    def __init__(
        self, database: Database, clock: Callable[[], float] = time.time, token_cipher: TokenCipher | None = None
    ) -> None:
        self._db = database
        self._clock = clock
        self._cipher = token_cipher
        with self._db.begin(True) as con:
            for statement in SCHEMA.format(serial=self._db.serial).split(";"):
                if statement.strip():
                    con.execute(statement)
        self.migrated = self._migrate()
        if token_cipher is not None:
            self._seal_stored_tokens()

    def _migrate(self) -> list[str]:
        """Adds every column of `MIGRATIONS` that the database lacks. Returns what it added."""
        added = []
        for table, column, definition in MIGRATIONS:
            try:
                # Its own transaction: on Postgres a failed statement spoils the transaction it is in.
                with self._db.begin(False) as con:
                    con.execute(f"SELECT {column} FROM {table} LIMIT 1").fetchall()
                continue
            except Exception:  # noqa: BLE001, S110 - the column is missing; each driver says so in its own type
                pass
            with self._db.begin(True) as con:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            added.append(f"{table}.{column}")
        return added

    def _seal_stored_tokens(self) -> None:
        """Encrypts tokens stored before a token key was configured."""
        assert self._cipher is not None
        with self._db.begin(True) as con:
            rows = con.execute("SELECT address, access_token FROM market_providers WHERE access_token <> ''").fetchall()
            for address, stored in rows:
                if not is_sealed(str(stored)):
                    con.execute(
                        "UPDATE market_providers SET access_token = ? WHERE address = ?",
                        (self._cipher.seal(str(stored), str(address)), str(address)),
                    )

    def _seal(self, token: str, address: str) -> str:
        return self._cipher.seal(token, address) if self._cipher is not None and token else token

    def _open(self, stored: str, address: str) -> str:
        if not is_sealed(stored):
            return stored
        if self._cipher is None:
            raise TokenKeyError("provider tokens in this database are encrypted and no token key is configured")
        return self._cipher.open(stored, address)

    def now(self) -> int:
        return int(self._clock())

    # ---- providers ---------------------------------------------------------------------

    def save_provider(
        self, address: str, endpoint: str, task_classes: Sequence[str], roles: Sequence[str], family: str,
        kind: str, status: str, issued_at: int, signature: str, access_token: str = "",
    ) -> bool:  # fmt: skip
        """Inserts or replaces a registration. A replacement must be newer than the stored one (so an old
        signed registration cannot be replayed) and keeps the stored kind. `status` is what a registration
        nobody has approved gets. It is given to a new provider, and again to an approved one whose
        endpoint, task classes, roles or family changed: the operator approved those, so a provider cannot
        change them and stay approved. Only the access token rotates without that. A suspended provider
        stays suspended whatever it sends. Returns whether it was stored."""
        values = (
            endpoint, json.dumps(list(task_classes)), json.dumps(list(roles)), family, issued_at, signature,
            self._seal(access_token, address),
        )  # fmt: skip
        with self._db.begin(True) as con:
            row = con.execute(
                "SELECT issued_at, endpoint, task_classes, roles, family, status FROM market_providers WHERE address = ?",
                (address,),
            ).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO market_providers (address, endpoint, task_classes, roles, family, issued_at,"
                    " signature, access_token, kind, status, registered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (address, *values, kind, status, self.now()),
                )
                return True
            if issued_at <= int(row[0]):
                return False
            approved = (str(row[1]), sorted(json.loads(row[2])), sorted(json.loads(row[3])), str(row[4]))
            unchanged = approved == (endpoint, sorted(task_classes), sorted(roles), family)
            kept = str(row[5]) if unchanged or str(row[5]) != "approved" else status
            con.execute(
                "UPDATE market_providers SET endpoint = ?, task_classes = ?, roles = ?, family = ?, issued_at = ?,"
                " signature = ?, access_token = ?, status = ? WHERE address = ?",
                (*values, kept, address),
            )
            return True

    def set_provider(self, address: str, *, status: str | None = None, kind: str | None = None) -> bool:
        if status is not None and status not in PROVIDER_STATUSES:
            raise ValueError(f"status must be one of {PROVIDER_STATUSES}")
        if kind is not None and kind not in ("wrapped", "independent"):
            raise ValueError("kind must be 'wrapped' or 'independent'")
        with self._db.begin(True) as con:
            changed = 0
            if status is not None:
                changed += con.execute("UPDATE market_providers SET status = ? WHERE address = ?", (status, address)).rowcount
            if kind is not None:
                changed += con.execute("UPDATE market_providers SET kind = ? WHERE address = ?", (kind, address)).rowcount
        return changed > 0

    def providers(self, status: str | None = None, with_tokens: bool = True) -> list[ProviderRow]:
        """`with_tokens=False` leaves every access token empty, for listings that must not need the key."""
        sql = (
            "SELECT address, endpoint, task_classes, roles, family, kind, status, issued_at, access_token"
            " FROM market_providers"
        )
        with self._db.begin(False) as con:
            rows = (
                con.execute(sql + " WHERE status = ? ORDER BY address", (status,)).fetchall()
                if status
                else con.execute(sql + " ORDER BY address").fetchall()
            )
        return [
            ProviderRow(
                str(r[0]), str(r[1]), tuple(json.loads(r[2])), tuple(json.loads(r[3])), str(r[4]), str(r[5]), str(r[6]),
                int(r[7]), self._open(str(r[8]), str(r[0])) if with_tokens else "",
            )
            for r in rows
        ]  # fmt: skip

    # ---- jobs --------------------------------------------------------------------------

    def add_job(
        self, *, job_key: str, receipt_id: str, origin: str, custody: str, key_id: int | None, caller: str,
        task_class: str, provider_a: str, provider_b: str, trusted: str, status: str, budget: int, expiry: int,
        outcome: str | None = None, agreed: bool = False, paid: tuple[int, int, int] = (0, 0, 0), fee: int = 0,
        not_before: int = 0, settlement: dict[str, Any] | None = None, channel_id: str | None = None,
        reason: str | None = None, position: int = 0, settle_by: int = 0,
    ) -> None:  # fmt: skip
        if origin not in ORIGINS:
            raise ValueError(f"origin must be one of {ORIGINS}")
        if status not in JOB_STATUSES:
            raise ValueError(f"status must be one of {JOB_STATUSES}")
        with self._db.begin(True) as con:
            con.execute(
                "INSERT INTO market_jobs (job_key, receipt_id, position, created_at, origin, custody, key_id, caller, task_class,"
                " provider_a, provider_b, trusted, status, outcome, agreed, paid_a, paid_b, paid_trusted, fee, charged,"
                " budget, expiry, not_before, settle_by, settlement, channel_id, reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_key, receipt_id, position, self.now(), origin, custody, key_id, caller, task_class, provider_a,
                    provider_b, trusted, status, outcome, int(agreed), *paid, fee, sum(paid) + fee, budget, expiry,
                    not_before, settle_by, None if settlement is None else json.dumps(settlement), channel_id, reason,
                ),
            )  # fmt: skip

    def add_upstream(
        self, job_key: str, provider: str, origin: str, *, service: str, intent: str, amount: int, currency: str,
        reference: str, confirmed: bool,
    ) -> None:  # fmt: skip
        with self._db.begin(True) as con:
            con.execute(
                "INSERT INTO market_upstream (job_key, provider, service, intent, amount, currency, reference,"
                " confirmed, origin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job_key, provider, service, intent, amount, currency, reference, int(confirmed), origin, self.now()),
            )

    def due(self, limit: int = 200) -> list[QueuedJob]:
        """Queued settlements whose time has come. Jobs that carry a trusted answer come first, the one
        whose trusted window ends soonest at the head: after that window the answer no longer settles.
        The rest follow, oldest first."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, receipt_id, key_id, caller, charged, budget, expiry, settlement FROM market_jobs"
                " WHERE status = 'queued' AND not_before <= ?"
                " ORDER BY CASE WHEN settle_by > 0 THEN 0 ELSE 1 END, settle_by, created_at, job_key LIMIT ?",
                (self.now(), limit),
            ).fetchall()
        return [
            QueuedJob(str(r[0]), str(r[1]), None if r[2] is None else int(r[2]), str(r[3]), int(r[4]), int(r[5]), int(r[6]), json.loads(r[7]))
            for r in rows
        ]  # fmt: skip

    def at_risk(self, before: int) -> list[QueuedJob]:
        """Jobs with a trusted answer that are not settled, whose trusted window ends before `before`,
        and whose answer has not been put on record: queued ones and ones waiting for an operator."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, receipt_id, key_id, caller, charged, budget, expiry, settlement FROM market_jobs"
                " WHERE status IN ('queued', 'simulated') AND settle_by > 0 AND settle_by <= ? AND posted = 0"
                " ORDER BY settle_by, job_key",
                (before,),
            ).fetchall()
        return [
            QueuedJob(str(r[0]), str(r[1]), None if r[2] is None else int(r[2]), str(r[3]), int(r[4]), int(r[5]), int(r[6]), json.loads(r[7]))
            for r in rows
        ]  # fmt: skip

    def waiting(self) -> list[tuple[str, int, int]]:
        """Every queued job as (job key, not_before, expiry), the one that can be submitted soonest first."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, not_before, expiry FROM market_jobs WHERE status = 'queued' ORDER BY not_before, job_key"
            ).fetchall()
        return [(str(r[0]), int(r[1]), int(r[2])) for r in rows]

    def mark_posted(self, job_key: str) -> None:
        with self._db.begin(True) as con:
            con.execute("UPDATE market_jobs SET posted = 1 WHERE job_key = ?", (job_key,))

    def mark(self, job_keys: Sequence[str], status: str, *, batch_id: int | None = None, reason: str | None = None) -> None:
        if status not in JOB_STATUSES:
            raise ValueError(f"status must be one of {JOB_STATUSES}")
        settled_at = self.now() if status == "settled" else None
        with self._db.begin(True) as con:
            for job_key in job_keys:
                con.execute(
                    "UPDATE market_jobs SET status = ?, batch_id = COALESCE(?, batch_id), reason = COALESCE(?, reason),"
                    " settled_at = COALESCE(?, settled_at) WHERE job_key = ?",
                    (status, batch_id, reason, settled_at, job_key),
                )

    def add_batch(self, jobs: int, transaction: dict[str, Any] | None, final: bool) -> int:
        with self._db.begin(True) as con:
            con.execute(
                "INSERT INTO market_batches (created_at, jobs, transaction_json, final) VALUES (?, ?, ?, ?)",
                (self.now(), jobs, None if transaction is None else json.dumps(transaction), int(final)),
            )
            return int(con.execute("SELECT MAX(id) FROM market_batches").fetchone()[0])

    def batches(self, unsent_only: bool = False) -> list[dict[str, Any]]:
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT id, created_at, jobs, transaction_json, tx_hash, final FROM market_batches ORDER BY id"
            ).fetchall()
        out = [
            {
                "id": int(r[0]), "created_at": int(r[1]), "jobs": int(r[2]),
                "transaction": None if r[3] is None else json.loads(r[3]), "tx_hash": r[4], "final": bool(r[5]),
            }
            for r in rows
        ]  # fmt: skip
        return [b for b in out if not unsent_only or (b["tx_hash"] is None and not b["final"])]

    def set_batch_hash(self, batch_id: int, tx_hash: str) -> list[str]:
        """Records the hash of the transaction an operator sent for a batch. Returns its simulated jobs."""
        with self._db.begin(True) as con:
            if con.execute("UPDATE market_batches SET tx_hash = ? WHERE id = ?", (tx_hash, batch_id)).rowcount == 0:
                return []
            rows = con.execute(
                "SELECT job_key FROM market_jobs WHERE batch_id = ? AND status = 'simulated'", (batch_id,)
            ).fetchall()
        return [str(r[0]) for r in rows]

    def job_settlement(self, job_key: str) -> dict[str, Any] | None:
        with self._db.begin(False) as con:
            row = con.execute("SELECT settlement FROM market_jobs WHERE job_key = ?", (job_key,)).fetchone()
        return None if row is None or row[0] is None else json.loads(row[0])

    def open_budget(self, caller: str) -> int:
        """The budgets of the caller's jobs that could still be settled: what its credit must cover."""
        with self._db.begin(False) as con:
            row = con.execute(
                "SELECT COALESCE(SUM(budget), 0) FROM market_jobs WHERE caller = ? AND expiry > ?"
                " AND status IN ('queued', 'simulated', 'superseded')",
                (caller, self.now()),
            ).fetchone()
        return int(row[0])

    def proofs(self, receipt_id: str) -> dict[str, Any]:
        """What proves a receipt's jobs on-chain: job keys, channel, settlement batch and its transaction
        hash once known, and every upstream payment the providers reported."""
        with self._db.begin(False) as con:
            jobs = con.execute(
                "SELECT j.job_key, j.status, j.channel_id, j.batch_id, b.tx_hash, j.reason FROM market_jobs j"
                " LEFT JOIN market_batches b ON b.id = j.batch_id WHERE j.receipt_id = ? ORDER BY j.created_at, j.position",
                (receipt_id,),
            ).fetchall()
            upstream = con.execute(
                "SELECT u.job_key, u.provider, u.service, u.intent, u.amount, u.currency, u.reference, u.confirmed"
                " FROM market_upstream u JOIN market_jobs j ON j.job_key = u.job_key WHERE j.receipt_id = ? ORDER BY u.id",
                (receipt_id,),
            ).fetchall()
        return {
            "jobs": [
                {
                    "job_key": str(r[0]), "settlement_status": str(r[1]), "channel_id": r[2],
                    "settlement_batch": None if r[3] is None else int(r[3]), "settlement_tx": r[4], "reason": r[5],
                }
                for r in jobs
            ],
            "upstream_payments": [
                {
                    "job_key": str(r[0]), "provider": str(r[1]), "service": str(r[2]), "intent": str(r[3]),
                    "amount": int(r[4]), "currency": str(r[5]), "reference": str(r[6]), "confirmed": bool(r[7]),
                }
                for r in upstream
            ],
        }  # fmt: skip

    # ---- public statistics ---------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        """Counts of what really happened, per window and per origin. Only settled jobs count; a job
        the operator's own accounts paid for is never in the third-party numbers."""
        now = self.now()
        out: dict[str, Any] = {}
        with self._db.begin(False) as con:
            kinds = {str(r[0]): str(r[1]) for r in con.execute("SELECT address, kind FROM market_providers").fetchall()}
            for label, seconds in WINDOWS:
                since = 0 if seconds is None else now - seconds
                jobs = con.execute(
                    "SELECT origin, provider_a, provider_b, trusted, paid_a, paid_b, paid_trusted, agreed, charged,"
                    " caller, batch_id FROM market_jobs WHERE status = 'settled' AND settled_at >= ?",
                    (since,),
                ).fetchall()
                payment_rows = con.execute(
                    "SELECT u.origin, u.service, u.provider, u.reference, u.amount FROM market_upstream u"
                    " JOIN market_providers p ON p.address = u.provider"
                    " WHERE u.created_at >= ? AND u.confirmed = 1 AND p.kind = 'wrapped' ORDER BY u.id",
                    (since,),
                ).fetchall()
                # One answer can serve two jobs of a request (the ladder): count each payment once.
                seen: set[tuple[str, str]] = set()
                payments: dict[tuple[str, str], list[int]] = {}
                for origin_, service, provider, reference, amount in payment_rows:
                    if reference and (str(provider), str(reference)) in seen:
                        continue
                    seen.add((str(provider), str(reference)))
                    entry = payments.setdefault((str(origin_), str(service)), [0, 0])
                    entry[0] += 1
                    entry[1] += int(amount)
                transactions = con.execute(
                    "SELECT COUNT(*) FROM market_batches WHERE tx_hash IS NOT NULL AND created_at >= ?", (since,)
                ).fetchone()
                per_origin: dict[str, Any] = {}
                for origin in ORIGINS:
                    rows = [r for r in jobs if r[0] == origin]
                    paid: dict[str, set[str]] = {"wrapped": set(), "independent": set()}
                    for r in rows:
                        for address, amount in ((r[1], r[4]), (r[2], r[5]), (r[3], r[6])):
                            if int(amount) > 0:
                                paid[kinds.get(str(address), "independent")].add(str(address))
                    upstream = {
                        service: {"payments": count, "value": value}
                        for (origin_, service), (count, value) in sorted(payments.items())
                        if origin_ == origin
                    }
                    per_origin[origin] = {
                        "jobs_settled": len(rows),
                        "jobs_agreed": sum(int(r[7]) for r in rows),
                        "share_agreed": (sum(int(r[7]) for r in rows) / len(rows)) if rows else None,
                        "value_settled": sum(int(r[8]) for r in rows),
                        "distinct_callers": len({str(r[9]) for r in rows}),
                        "distinct_providers_paid": {kind: len(addresses) for kind, addresses in paid.items()},
                        "upstream_mpp_payments": upstream,
                        "upstream_mpp_payments_total": {
                            "payments": sum(v["payments"] for v in upstream.values()),
                            "value": sum(v["value"] for v in upstream.values()),
                        },
                    }
                out[label] = {"settlement_transactions": int(transactions[0]), **per_origin}
        return out
