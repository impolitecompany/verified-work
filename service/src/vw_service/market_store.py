"""Storage for the provider market: registered providers, jobs and their proofs, upstream payments,
settlement batches. Same database and the same portable SQL as `store.py`.

Amounts are integers in the settlement token's base units. No prompt text is stored.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .db import Connection, Database
from .token_vault import TokenCipher, TokenKeyError, is_sealed

ORIGINS = ("third_party", "trial", "operator")
POSTED_BUILT, POSTED_DONE = 2, 1
PROVIDER_STATUSES = ("pending", "approved", "suspended")
SIZES = ("small", "medium", "large")
PRIVACY = ("no_retention", "attested")  # written terms; proof from the hardware. Each covers those before it.
# queued: a settlement is waiting to be submitted. simulated: it passed simulation and is in an unsigned
# batch an operator has yet to send. settled: the contract (or the in-memory mirror) settled it.
# ("superseded" is in rows written before the contract had a mid rung, when a request could take two jobs.)
JOB_STATUSES = ("queued", "simulated", "settled", "rejected", "abandoned")
DECIDERS = ("low_cost", "mid", "trusted", "nobody")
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
    signature TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    privacy TEXT NOT NULL DEFAULT ''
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
    mid TEXT NOT NULL DEFAULT '',
    trusted TEXT NOT NULL,
    status TEXT NOT NULL,
    outcome TEXT,
    decided_by TEXT,
    agreed BIGINT NOT NULL DEFAULT 0,
    paid_a BIGINT NOT NULL DEFAULT 0,
    paid_b BIGINT NOT NULL DEFAULT 0,
    paid_mid BIGINT NOT NULL DEFAULT 0,
    paid_trusted BIGINT NOT NULL DEFAULT 0,
    fee BIGINT NOT NULL DEFAULT 0,
    charged BIGINT NOT NULL DEFAULT 0,
    budget BIGINT NOT NULL,
    expiry BIGINT NOT NULL,
    not_before BIGINT NOT NULL DEFAULT 0,
    settle_by BIGINT NOT NULL DEFAULT 0,
    posted BIGINT NOT NULL DEFAULT 0,
    absorbed BIGINT NOT NULL DEFAULT 0,
    settlement TEXT,
    batch_id BIGINT,
    channel_id TEXT,
    reason TEXT,
    settled_at BIGINT,
    release_tag TEXT NOT NULL DEFAULT '',
    request_ref TEXT NOT NULL DEFAULT '',
    key_debited BIGINT NOT NULL DEFAULT 1,
    price_due BIGINT NOT NULL DEFAULT 0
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
CREATE TABLE IF NOT EXISTS market_prepares (
    id {serial},
    request_ref TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    release_tag TEXT NOT NULL,
    origin TEXT NOT NULL,
    task_class TEXT NOT NULL,
    provider TEXT NOT NULL,
    ready BIGINT,
    paid_now BIGINT,
    cost_nano BIGINT,
    service TEXT NOT NULL,
    intent TEXT NOT NULL,
    amount BIGINT NOT NULL,
    reference TEXT NOT NULL,
    job_key TEXT NOT NULL,
    in_job BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS market_prepares_request ON market_prepares(request_ref);
CREATE TABLE IF NOT EXISTS market_nonces (
    caller TEXT PRIMARY KEY,
    next_nonce BIGINT NOT NULL
);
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
    # Who runs it and which model, as the provider gave them. For people to read only.
    name: str = ""
    model: str = ""
    # Labels the operator gives after checking, one of SIZES and of PRIVACY; "" is not checked. Never taken
    # from the provider, and dropped when it registers anything new.
    size: str = ""
    privacy: str = ""

    @property
    def operator(self) -> str:
        """Who runs it, for telling two providers apart; "" is unknown, and two unknowns may be the same."""
        return " ".join(self.name.lower().split())

    def may_pair(self, other: ProviderRow, cross_family: bool) -> bool:
        """Whether agreement between the two counts: another operator, and another vendor's model."""
        return (not self.operator or self.operator != other.operator) and not (cross_family and self.family == other.family)

    def with_roles(self, roles: tuple[str, ...]) -> ProviderRow:
        return replace(self, roles=roles)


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
    absorbed: int = 0  # the part of `charged` that the key was never debited (see `MarketStore.adopt`)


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
    # The mid rung (contract domain version 2): the job's mid provider ('' when it has none), what it is
    # paid, and which rung decided the job (one of DECIDERS; NULL for jobs written before).
    ("market_jobs", "mid", "TEXT NOT NULL DEFAULT ''"),
    ("market_jobs", "paid_mid", "BIGINT NOT NULL DEFAULT 0"),
    ("market_jobs", "decided_by", "TEXT"),
    # What a job charges on-chain beyond what its API key was debited: the operator bears it. Set when a
    # settlement was rebuilt with an answer its provider posted on-chain (`MarketStore.adopt`).
    ("market_jobs", "absorbed", "BIGINT NOT NULL DEFAULT 0"),
    # Telemetry for routing studies: the release that ran the job (its prompt and parser come with it) and
    # the request it belongs to, shared with its rows in market_prepares. '' for jobs written before.
    ("market_jobs", "release_tag", "TEXT NOT NULL DEFAULT ''"),
    ("market_jobs", "request_ref", "TEXT NOT NULL DEFAULT ''"),
    ("market_providers", "name", "TEXT NOT NULL DEFAULT ''"),
    ("market_providers", "model", "TEXT NOT NULL DEFAULT ''"),
    ("market_providers", "size", "TEXT NOT NULL DEFAULT ''"),
    ("market_providers", "privacy", "TEXT NOT NULL DEFAULT ''"),
    # 0 when the relayer did not debit the job's key, because the job is billed by a hold (billing.py): a
    # rejected job then gives back its price or nothing, never the relayer's charge.
    ("market_jobs", "key_debited", "BIGINT NOT NULL DEFAULT 1"),
    # 1 when such a job was rejected, refundably, before its price was recorded (a flush inside the request):
    # whoever records the price then gives it back in the same transaction (`Billing.record_in`).
    ("market_jobs", "price_due", "BIGINT NOT NULL DEFAULT 0"),
)


class RegistrationChanged(ValueError):
    """The stored registration is not the one an approval named."""

    def __init__(self, address: str, expected: int, stored: int) -> None:
        super().__init__(
            f"provider {address} registered again: the stored registration has issued_at {stored}, not {expected}. "
            "Nothing was changed; look at the provider again (list-providers) and approve what is stored now"
        )
        self.expected, self.stored = expected, stored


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
        kind: str, status: str, issued_at: int, signature: str, access_token: str = "", name: str = "", model: str = "",
    ) -> bool:  # fmt: skip
        """Inserts or replaces a registration. A replacement must be newer than the stored one (so an old
        signed registration cannot be replayed) and keeps the stored kind. `status` is what a registration
        nobody has approved gets. It is given to a new provider, and again to an approved one whose
        endpoint, task classes, roles, family, name or model changed: the operator approved those, so a provider cannot
        change them and stay approved. Only the access token rotates without that. A suspended provider
        stays suspended whatever it sends. Returns whether it was stored."""
        values = (
            endpoint, json.dumps(list(task_classes)), json.dumps(list(roles)), family, issued_at, signature,
            self._seal(access_token, address), name, model,
        )  # fmt: skip
        with self._db.begin(True) as con:
            row = con.execute(
                "SELECT issued_at, endpoint, task_classes, roles, family, status, name, model FROM market_providers"
                " WHERE address = ?",
                (address,),
            ).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO market_providers (address, endpoint, task_classes, roles, family, issued_at,"
                    " signature, access_token, name, model, kind, status, registered_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (address, *values, kind, status, self.now()),
                )
                return True
            if issued_at <= int(row[0]):
                return False
            approved = (str(row[1]), sorted(json.loads(row[2])), sorted(json.loads(row[3])), str(row[4]),
                        str(row[6]), str(row[7]))  # fmt: skip
            unchanged = approved == (endpoint, sorted(task_classes), sorted(roles), family, name, model)
            kept = str(row[5]) if unchanged or str(row[5]) != "approved" else status
            con.execute(
                "UPDATE market_providers SET endpoint = ?, task_classes = ?, roles = ?, family = ?, issued_at = ?,"
                " signature = ?, access_token = ?, name = ?, model = ?, status = ? WHERE address = ?",
                (*values, kept, address),
            )
            if not unchanged:  # the labels were given to what was registered before
                con.execute("UPDATE market_providers SET size = '', privacy = '' WHERE address = ?", (address,))
            return True

    def set_provider(
        self, address: str, *, status: str | None = None, kind: str | None = None, issued_at: int | None = None,
        name: str | None = None, model: str | None = None, size: str | None = None, privacy: str | None = None,
    ) -> bool:  # fmt: skip
        """Changes a provider's status, kind, labels, or the name and model that the market's list shows. Approving is bound to the registration that was looked
        at: `issued_at` must be given and must be the stored registration's, checked in the same
        statement that sets the status, so a provider that registers again while the operator decides is
        not approved for an endpoint, roles, task classes or family nobody saw. Raises
        `RegistrationChanged` when it is not; nothing is changed then. Returns whether the provider exists."""
        if status is not None and status not in PROVIDER_STATUSES:
            raise ValueError(f"status must be one of {PROVIDER_STATUSES}")
        if kind is not None and kind not in ("wrapped", "independent"):
            raise ValueError("kind must be 'wrapped' or 'independent'")
        if size and size not in SIZES:
            raise ValueError(f"size must be one of {SIZES}, or empty")
        if privacy and privacy not in PRIVACY:
            raise ValueError(f"privacy must be one of {PRIVACY}, or empty")
        if status == "approved" and issued_at is None:
            raise ValueError("approving needs issued_at, the one of the registration that was reviewed (list-providers shows it)")
        if (size or privacy) and issued_at is None:  # buyers rely on them: bound to what was reviewed, like an approval
            raise ValueError("a size or privacy label needs issued_at, the one of the registration that was reviewed")
        with self._db.begin(True) as con:
            row = con.execute("SELECT issued_at FROM market_providers WHERE address = ?", (address,)).fetchone()
            if row is None:
                return False
            if issued_at is not None:
                # Whatever else was asked for is bound to the same registration, and applied only with it.
                if status is None:
                    matched = int(row[0]) == issued_at
                else:
                    matched = con.execute(
                        "UPDATE market_providers SET status = ? WHERE address = ? AND issued_at = ?",
                        (status, address, issued_at),
                    ).rowcount == 1  # fmt: skip
                if not matched:
                    raise RegistrationChanged(address, issued_at, int(row[0]))
            elif status is not None:
                con.execute("UPDATE market_providers SET status = ? WHERE address = ?", (status, address))
            if kind is not None:
                con.execute("UPDATE market_providers SET kind = ? WHERE address = ?", (kind, address))
            if name is not None:
                con.execute("UPDATE market_providers SET name = ? WHERE address = ?", (name, address))
            if model is not None:
                con.execute("UPDATE market_providers SET model = ? WHERE address = ?", (model, address))
            if size is not None:
                con.execute("UPDATE market_providers SET size = ? WHERE address = ?", (size, address))
            if privacy is not None:
                con.execute("UPDATE market_providers SET privacy = ? WHERE address = ?", (privacy, address))
        return True

    def providers(self, status: str | None = None, with_tokens: bool = True) -> list[ProviderRow]:
        """`with_tokens=False` leaves every access token empty, for listings that must not need the key."""
        sql = (
            "SELECT address, endpoint, task_classes, roles, family, kind, status, issued_at, access_token, name, model,"
            " size, privacy FROM market_providers"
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
                int(r[7]), self._open(str(r[8]), str(r[0])) if with_tokens else "", str(r[9]), str(r[10]),
                str(r[11]), str(r[12]),
            )
            for r in rows
        ]  # fmt: skip

    # ---- jobs --------------------------------------------------------------------------

    def add_job(
        self, *, job_key: str, receipt_id: str, origin: str, custody: str, key_id: int | None, caller: str,
        task_class: str, provider_a: str, provider_b: str, trusted: str, status: str, budget: int, expiry: int,
        mid: str = "", outcome: str | None = None, decided_by: str | None = None, agreed: bool = False,
        paid: tuple[int, int, int, int] = (0, 0, 0, 0), fee: int = 0,
        not_before: int = 0, settlement: dict[str, Any] | None = None, channel_id: str | None = None,
        reason: str | None = None, position: int = 0, settle_by: int = 0, release: str = "", request_ref: str = "",
        key_debited: bool = True,
    ) -> None:  # fmt: skip
        """`paid` is what providers A, B, mid and trusted are paid; `mid` is '' for a job without a mid rung."""
        if decided_by is not None and decided_by not in DECIDERS:
            raise ValueError(f"decided_by must be one of {DECIDERS}")
        if origin not in ORIGINS:
            raise ValueError(f"origin must be one of {ORIGINS}")
        if status not in JOB_STATUSES:
            raise ValueError(f"status must be one of {JOB_STATUSES}")
        with self._db.begin(True) as con:
            con.execute(
                "INSERT INTO market_jobs (job_key, receipt_id, position, created_at, origin, custody, key_id, caller, task_class,"
                " provider_a, provider_b, mid, trusted, status, outcome, decided_by, agreed, paid_a, paid_b, paid_mid,"
                " paid_trusted, fee, charged, budget, expiry, not_before, settle_by, settlement, channel_id, reason,"
                " release_tag, request_ref, key_debited)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_key, receipt_id, position, self.now(), origin, custody, key_id, caller, task_class, provider_a,
                    provider_b, mid, trusted, status, outcome, decided_by, int(agreed), *paid, fee, sum(paid) + fee,
                    budget, expiry,
                    not_before, settle_by, None if settlement is None else json.dumps(settlement), channel_id, reason,
                    release, request_ref, int(key_debited),
                ),
            )  # fmt: skip

    @staticmethod
    def key_debited_in(con: Connection, job_key: str) -> bool:
        row = con.execute("SELECT key_debited FROM market_jobs WHERE job_key = ?", (job_key,)).fetchone()
        return row is not None and bool(row[0])

    @staticmethod
    def owe_price_in(con: Connection, job_key: str) -> None:
        con.execute("UPDATE market_jobs SET price_due = 1 WHERE job_key = ?", (job_key,))

    @staticmethod
    def price_due_in(con: Connection, receipt_id: str) -> bool:
        return con.execute("SELECT 1 FROM market_jobs WHERE receipt_id = ? AND price_due = 1", (receipt_id,)).fetchone() is not None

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

    def split_deciders(self, task_class: str) -> tuple[int, int]:
        """Of the jobs in a class whose pair split, how many the mid rung decided and how many the last."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT decided_by, COUNT(*) FROM market_jobs WHERE task_class = ? AND decided_by IN ('mid', 'trusted')"
                " GROUP BY decided_by",
                (task_class,),
            ).fetchall()
        counts = {str(row[0]): int(row[1]) for row in rows}
        return counts.get("mid", 0), counts.get("trusted", 0)

    def add_prepares(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """One row per provider asked to `prepare` for a request: what it said, what it reports the call cost
        and whether it ended up in the request's job. A paid call whose provider is in no job shows up only
        here, so blanks and replacements can be counted in upstream spend."""
        if not rows:
            return
        now = self.now()
        with self._db.begin(True) as con:
            for row in rows:
                con.execute(
                    "INSERT INTO market_prepares (request_ref, created_at, release_tag, origin, task_class, provider, ready,"
                    " paid_now, cost_nano, service, intent, amount, reference, job_key, in_job)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["request_ref"], now, row["release"], row["origin"], row["task_class"], row["provider"],
                        None if row["ready"] is None else int(row["ready"]),
                        None if row["paid_now"] is None else int(row["paid_now"]), row["cost_nano"],
                        row["service"], row["intent"], row["amount"], row["reference"], row["job_key"], int(row["in_job"]),
                    ),
                )  # fmt: skip

    def due(self, limit: int = 200) -> list[QueuedJob]:
        """Queued settlements whose time has come. Jobs that carry a mid or trusted answer come first, the
        one whose answer window ends soonest at the head: after that window the answer no longer settles.
        The rest follow, oldest first."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, receipt_id, key_id, caller, charged, budget, expiry, settlement, absorbed FROM market_jobs"
                " WHERE status = 'queued' AND not_before <= ?"
                " ORDER BY CASE WHEN settle_by > 0 THEN 0 ELSE 1 END, settle_by, created_at, job_key LIMIT ?",
                (self.now(), limit),
            ).fetchall()
        return [
            QueuedJob(str(r[0]), str(r[1]), None if r[2] is None else int(r[2]), str(r[3]), int(r[4]), int(r[5]), int(r[6]), json.loads(r[7]), int(r[8]))
            for r in rows
        ]  # fmt: skip

    def adopt(
        self, job_key: str, *, settlement: dict[str, Any], outcome: str, decided_by: str, agreed: bool,
        paid: tuple[int, int, int, int], fee: int, not_before: int, absorbed: int,
    ) -> bool:  # fmt: skip
        """Replaces a queued job's settlement by one that carries an answer its provider posted on-chain,
        with what that settlement pays. `absorbed` is what it charges beyond what the job's key was
        debited. Only a queued job is changed; returns whether one was."""
        with self._db.begin(True) as con:
            cursor = con.execute(
                "UPDATE market_jobs SET settlement = ?, outcome = ?, decided_by = ?, agreed = ?, paid_a = ?, paid_b = ?,"
                " paid_mid = ?, paid_trusted = ?, fee = ?, charged = ?, not_before = ?, absorbed = ?, reason = ?"
                " WHERE job_key = ? AND status = 'queued'",
                (
                    json.dumps(settlement), outcome, decided_by, int(agreed), *paid, fee, sum(paid) + fee, not_before,
                    absorbed, "ADOPTED_POSTED_ANSWER", job_key,
                ),
            )  # fmt: skip
            return bool(cursor.rowcount)

    def at_risk(self, before: int, built: bool = False) -> list[QueuedJob]:
        """Jobs with a mid or trusted answer that are not settled, whose answer window ends before `before`,
        and whose answers have not been put on record: queued ones and ones waiting for an operator.
        `built=True`: those for which the transaction was built and is not known to be on record."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, receipt_id, key_id, caller, charged, budget, expiry, settlement, absorbed FROM market_jobs"
                " WHERE status IN ('queued', 'simulated') AND settle_by > 0 AND settle_by <= ? AND posted = ?"
                " ORDER BY settle_by, job_key",
                (before, POSTED_BUILT if built else 0),
            ).fetchall()
        return [
            QueuedJob(str(r[0]), str(r[1]), None if r[2] is None else int(r[2]), str(r[3]), int(r[4]), int(r[5]), int(r[6]), json.loads(r[7]), int(r[8]))
            for r in rows
        ]  # fmt: skip

    def waiting(self) -> list[tuple[str, int, int]]:
        """Every queued job as (job key, not_before, expiry), the one that can be submitted soonest first."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, not_before, expiry FROM market_jobs WHERE status = 'queued' ORDER BY not_before, job_key"
            ).fetchall()
        return [(str(r[0]), int(r[1]), int(r[2])) for r in rows]

    def mark_posted(self, job_key: str, state: int = POSTED_DONE) -> None:
        """`POSTED_BUILT`: the transactions that put the job's answers on record exist, unsent.
        `POSTED_DONE`: nothing more to do for it (on record, settled, or too late)."""
        with self._db.begin(True) as con:
            con.execute("UPDATE market_jobs SET posted = ? WHERE job_key = ?", (state, job_key))

    def has_job(self, job_key: str) -> bool:
        with self._db.begin(False) as con:
            return con.execute("SELECT 1 FROM market_jobs WHERE job_key = ?", (job_key,)).fetchone() is not None

    def mark(
        self, job_keys: Sequence[str], status: str, *, only_from: Sequence[str], batch_id: int | None = None,
        reason: str | None = None,
    ) -> list[str]:  # fmt: skip
        """Moves jobs to `status`, each only if it is still in one of `only_from`, and returns the keys
        that moved. Whoever acts on a transition (a refund, telling providers) acts on that list only, so
        two flushes that read the same queue (the service and `admin flush`, say) cannot both refund a job."""
        if status not in JOB_STATUSES or any(state not in JOB_STATUSES for state in only_from) or not only_from:
            raise ValueError(f"statuses must be among {JOB_STATUSES}")
        settled_at = self.now() if status == "settled" else None
        marks = ", ".join("?" for _ in only_from)
        moved = []
        with self._db.begin(True) as con:
            for job_key in job_keys:
                cursor = con.execute(
                    "UPDATE market_jobs SET status = ?, batch_id = COALESCE(?, batch_id), reason = COALESCE(?, reason),"
                    f" settled_at = COALESCE(?, settled_at) WHERE job_key = ? AND status IN ({marks})",
                    (status, batch_id, reason, settled_at, job_key, *only_from),
                )
                if cursor.rowcount == 1:
                    moved.append(job_key)
        return moved

    def reject(
        self, jobs: Sequence[QueuedJob], reason: str, *, only_from: Sequence[str] = ("queued",),
        refund: Callable[[Connection, QueuedJob], None] | None = None,
    ) -> list[str]:  # fmt: skip
        """Marks jobs rejected and gives back what a custodial job was debited, in ONE transaction: a job
        is never rejected without its refund, nor refunded without being rejected, whatever fails in
        between. Each job moves only from `only_from`; `refund(connection, job)` runs, inside the same
        transaction, for exactly the jobs that moved. Returns their keys."""
        if any(state not in JOB_STATUSES for state in only_from) or not only_from:
            raise ValueError(f"statuses must be among {JOB_STATUSES}")
        marks = ", ".join("?" for _ in only_from)
        moved = []
        with self._db.begin(True) as con:
            for job in jobs:
                cursor = con.execute(
                    f"UPDATE market_jobs SET status = 'rejected', reason = ? WHERE job_key = ? AND status IN ({marks})",
                    (reason, job.job_key, *only_from),
                )
                if cursor.rowcount != 1:
                    continue
                moved.append(job.job_key)
                if refund is not None:
                    refund(con, job)
        return moved

    def next_nonce(self, caller: str, start: int) -> int:
        """The caller's next job nonce: consecutive numbers, counted here, the first one `start`.

        Consecutive on purpose. The contract keeps used nonces in a bitmap, one storage word per 256
        nonces (`nonce >> 8`): a random nonce writes a new word for every job, which on Tempo costs about
        250,000 gas, while consecutive ones write a new word once in 256 jobs. A nonce handed out and then
        not used (the job was abandoned) is simply skipped."""
        with self._db.begin(True) as con:
            if con.execute("UPDATE market_nonces SET next_nonce = next_nonce + 1 WHERE caller = ?", (caller,)).rowcount == 0:
                con.execute("INSERT INTO market_nonces (caller, next_nonce) VALUES (?, ?)", (caller, start + 1))
                return start
            return int(con.execute("SELECT next_nonce FROM market_nonces WHERE caller = ?", (caller,)).fetchone()[0]) - 1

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

    def batch_jobs(self, batch_id: int) -> list[str]:
        """The batch's jobs that still wait for their transaction."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key FROM market_jobs WHERE batch_id = ? AND status = 'simulated'", (batch_id,)
            ).fetchall()
        return [str(r[0]) for r in rows]

    def stranded(self, expired_before: int, limit: int = 50) -> list[QueuedJob]:
        """Jobs put in a batch (`simulated`) that expired before `expired_before` and are still not known to be
        settled: their transaction never confirmed and they were not requeued again. Jobs already found
        settled on chain by their nonce, or unreadable (reasons `STRANDED_...`), are left to the operator and not listed."""
        with self._db.begin(False) as con:
            rows = con.execute(
                "SELECT job_key, receipt_id, key_id, caller, charged, budget, expiry, settlement, absorbed FROM market_jobs"
                " WHERE status = 'simulated' AND expiry < ? AND (reason IS NULL OR reason NOT LIKE 'STRANDED_%')"
                " ORDER BY expiry, job_key LIMIT ?",
                (expired_before, limit),
            ).fetchall()
        return [
            QueuedJob(str(r[0]), str(r[1]), None if r[2] is None else int(r[2]), str(r[3]), int(r[4]), int(r[5]), int(r[6]), json.loads(r[7]), int(r[8]))
            for r in rows
        ]  # fmt: skip

    def note(self, job_key: str, reason: str) -> None:
        """Sets a job's reason, leaving its status alone."""
        with self._db.begin(True) as con:
            con.execute("UPDATE market_jobs SET reason = ? WHERE job_key = ?", (reason[:300], job_key))

    def requeue(self, job_keys: Sequence[str], reason: str) -> list[str]:
        """Puts simulated jobs back in the queue, ONCE each: a job requeued before stays where it is (for the
        operator). The next flush simulates it again, and settles or rejects (and refunds) it the usual way."""
        moved = []
        with self._db.begin(True) as con:
            for job_key in job_keys:
                cursor = con.execute(
                    "UPDATE market_jobs SET status = 'queued', batch_id = NULL, reason = ? WHERE job_key = ?"
                    " AND status = 'simulated' AND (reason IS NULL OR reason NOT LIKE 'requeued%')",
                    (("requeued: " + reason)[:300], job_key),
                )
                if cursor.rowcount == 1:
                    moved.append(job_key)
        return moved

    def set_batch_hash(self, batch_id: int, tx_hash: str) -> list[str]:
        """Records the hash of the transaction an operator sent for a batch, which takes the batch out of
        the unsent ones: call it once the chain shows what the batch was for. Returns its simulated jobs."""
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
                " AND status IN ('queued', 'simulated')",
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
                    " caller, batch_id, mid, paid_mid, decided_by FROM market_jobs"
                    " WHERE status = 'settled' AND settled_at >= ?",
                    (since,),
                ).fetchall()
                payment_rows = con.execute(
                    "SELECT u.origin, u.service, u.provider, u.reference, u.amount FROM market_upstream u"
                    " JOIN market_providers p ON p.address = u.provider"
                    " WHERE u.created_at >= ? AND u.confirmed = 1 AND p.kind = 'wrapped' ORDER BY u.id",
                    (since,),
                ).fetchall()
                # Count each payment once, however many rows report it.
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
                        for address, amount in ((r[1], r[4]), (r[2], r[5]), (r[3], r[6]), (r[11], r[12])):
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
                        # Which rung decided: the low-cost pair by agreeing, the mid provider by siding with
                        # one of them, the trusted provider, or nobody (no answer; nobody is paid).
                        "jobs_decided_by": {
                            rung: sum(1 for r in rows if (r[13] or ("low_cost" if int(r[7]) else None)) == rung)
                            for rung in DECIDERS
                        },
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
