"""The database behind `Store`: SQLite (default) or Postgres, chosen by one target string.

`Store` writes every statement once, in the SQL both engines accept, with `?` placeholders. A
`Database` only supplies what differs: how a transaction is opened, how placeholders are spelled,
and the column type of an auto-numbered id. So the SQL that runs on Postgres is the SQL the SQLite
tests run.

Both engines give the same guarantee to `Store`: write transactions run one at a time (SQLite with
`BEGIN IMMEDIATE`; Postgres with one transaction-scoped advisory lock), so a check followed by a
write inside one transaction cannot be interleaved with another writer, in this process or another.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from typing import Any, Protocol

POSTGRES_SCHEMES = ("postgres://", "postgresql://")
SQLITE_SCHEME = "sqlite:///"
# Every vw_service write transaction takes this advisory lock. Any 64-bit number; "vwsv" in ASCII.
ADVISORY_LOCK_ID = 0x76777376


class DatabaseError(Exception):
    """The configured database cannot be used (bad target, missing driver)."""


class Cursor(Protocol):
    @property
    def rowcount(self) -> int: ...
    def fetchone(self) -> Any: ...
    def fetchall(self) -> list[Any]: ...


class Connection(Protocol):
    def execute(self, sql: str, params: Sequence[Any] = ()) -> Cursor: ...


class Database(Protocol):
    kind: str  # "sqlite" | "postgres"
    serial: str  # column definition of an auto-numbered integer primary key

    def begin(self, write: bool) -> AbstractContextManager[Connection]:
        """A `Connection` inside one transaction; commits on a clean exit, rolls back on an exception."""
        ...


class _SqliteConnection:
    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Cursor:
        return self._con.execute(sql, tuple(params))


class SqliteDatabase:
    """One short-lived connection per transaction, so it is safe to call from any thread."""

    kind = "sqlite"
    serial = "INTEGER PRIMARY KEY AUTOINCREMENT"

    def __init__(self, path: str) -> None:
        self.path = path
        con = sqlite3.connect(self.path, timeout=10.0)
        try:
            con.execute("PRAGMA journal_mode = WAL")
        finally:
            con.close()

    @contextmanager
    def begin(self, write: bool) -> Iterator[Connection]:
        con = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        try:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA synchronous = NORMAL")  # safe with WAL: a crash cannot corrupt, only lose the tail
            con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield _SqliteConnection(con)
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()


def to_postgres(sql: str) -> str:
    """`?` placeholders to psycopg's `%s`; a literal `%` (as in LIKE 'x%') is doubled."""
    return sql.replace("%", "%%").replace("?", "%s")


class _PostgresConnection:
    def __init__(self, con: Any) -> None:
        self._con = con

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Cursor:
        cursor: Cursor = self._con.execute(to_postgres(sql), tuple(params))
        return cursor


class PostgresDatabase:
    """One connection, reused, guarded by a lock; reopened if the server dropped it.

    The service already runs one job at a time, so a pool would buy nothing here. `connect` is an
    injection point for tests; by default it is `psycopg.connect(url, autocommit=True)`.
    """

    kind = "postgres"
    serial = "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"

    def __init__(self, url: str, connect: Callable[[], Any] | None = None) -> None:
        if connect is None:
            try:
                import psycopg
            except ImportError:  # pragma: no cover - psycopg is a declared dependency
                raise DatabaseError("a postgres database needs the psycopg package") from None

            def connect() -> Any:
                return psycopg.connect(url, autocommit=True, connect_timeout=10)

        self._connect = connect
        self._lock = threading.Lock()
        self._con: Any = None

    def _open_transaction(self, write: bool) -> Any:
        """A connection with a transaction started. One reconnect if the kept connection has gone away."""
        start = "BEGIN" if write else "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
        for attempt in (0, 1):
            if self._con is None or getattr(self._con, "closed", False):
                self._con = self._connect()
            try:
                self._con.execute(start)
                return self._con
            except Exception:
                self._discard()
                if attempt:
                    raise
        raise AssertionError("unreachable")

    def _discard(self) -> None:
        con, self._con = self._con, None
        if con is not None:
            with suppress(Exception):  # it is being thrown away
                con.close()

    @contextmanager
    def begin(self, write: bool) -> Iterator[Connection]:
        with self._lock:
            con = self._open_transaction(write)
            try:
                if write:
                    con.execute("SELECT pg_advisory_xact_lock(%s)", (ADVISORY_LOCK_ID,))
                yield _PostgresConnection(con)
                con.execute("COMMIT")
            except BaseException:
                try:
                    con.execute("ROLLBACK")
                except Exception:  # noqa: BLE001 - the connection is unusable; the next transaction reconnects
                    self._discard()
                raise

    def close(self) -> None:
        with self._lock:
            self._discard()


def has_table(database: Database, table: str) -> bool:
    """Probed in its own transaction, for the reason given in `add_missing_columns`."""
    try:
        with database.begin(False) as con:
            con.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
    except Exception:  # noqa: BLE001 - missing; each driver says so in its own type
        return False
    return True


def add_missing_columns(database: Database, migrations: Sequence[tuple[str, str, str]]) -> list[str]:
    """Adds every (table, column, definition) the database lacks, each probed and added in its own
    transaction (on Postgres a failed statement spoils the transaction it is in). Returns what it added."""
    added = []
    for table, column, definition in migrations:
        try:
            with database.begin(False) as con:
                con.execute(f"SELECT {column} FROM {table} LIMIT 1").fetchall()
            continue
        except Exception:  # noqa: BLE001, S110 - the column is missing; each driver says so in its own type
            pass
        with database.begin(True) as con:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        added.append(f"{table}.{column}")
    return added


def database_kind(target: str) -> str:
    return "postgres" if target.startswith(POSTGRES_SCHEMES) else "sqlite"


def open_database(target: str) -> Database:
    """`target` is a SQLite file path, `sqlite:///PATH`, or a `postgres://` / `postgresql://` URL."""
    if target.startswith(POSTGRES_SCHEMES):
        return PostgresDatabase(target)
    if target.startswith(SQLITE_SCHEME):
        target = target[len(SQLITE_SCHEME) :]
    elif "://" in target:
        raise DatabaseError("the database URL must start with postgres://, postgresql:// or sqlite:///")
    if not target:
        raise DatabaseError("the SQLite path is empty")
    return SqliteDatabase(target)
