"""SQLite Database Adapter implementing DatabaseAdapter protocol."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from workflow_engine.db.adapter import QueryResult, Transaction
from workflow_engine.db.config import DBConfig
from workflow_engine.db.errors import (
    ConnectionFailedError,
    ConstraintViolationError,
    DatabaseError,
    TransactionError,
)
from workflow_engine.db.pool import ConnectionPool

class SqliteTransaction:
    """Active transaction on SQLite connection."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock
        self._active = True

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> QueryResult:
        if not self._active:
            raise TransactionError("Transaction is already closed")
        try:
            with self._lock:
                cursor = self._conn.cursor()
                if params is not None:
                    cursor.execute(sql, params)
                else:
                    cursor.execute(sql)
                rows = [dict(r) for r in cursor.fetchall()] if cursor.description else []
                return QueryResult(rows=rows, rowcount=cursor.rowcount, lastrowid=cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ConstraintViolationError(str(exc)) from exc
        except sqlite3.OperationalError as exc:
            raise DatabaseError(str(exc)) from exc

    def fetch_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        res = self.execute(sql, params)
        return res.rows[0] if res.rows else None

    def fetch_all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self.execute(sql, params).rows

    def commit(self) -> None:
        if not self._active:
            raise TransactionError("Transaction is already closed")
        with self._lock:
            self._conn.commit()

    def rollback(self) -> None:
        if not self._active:
            return
        with self._lock:
            self._conn.rollback()

    def savepoint(self, name: str) -> None:
        self.execute(f"SAVEPOINT {name}")

    def rollback_to_savepoint(self, name: str) -> None:
        self.execute(f"ROLLBACK TO SAVEPOINT {name}")

    def _close(self) -> None:
        self._active = False


class SqliteDatabaseAdapter:
    """Concrete SQLite adapter satisfying DatabaseAdapter protocol.

    Connections are pooled exactly like PostgreSQL's, with one deliberate
    difference: a `:memory:` database belongs to ONE connection, so it cannot be
    pooled usefully (every new connection would be an empty database). In that
    case the adapter keeps a single shared connection and serialises access with
    its lock. A file-backed database gets a real pool.
    """

    def __init__(self, config: DBConfig | None = None) -> None:
        self._config = config or DBConfig(driver="sqlite", database=":memory:")
        self._lock = threading.RLock()
        self._pool: ConnectionPool | None = None
        # Per-thread scope state, mirroring the PostgreSQL adapter: a transaction
        # stays on one connection, and a statement issued inside a scope joins it.
        self._local = threading.local()
        # :memory: has to share one connection; everything else is pooled.
        self._shared: sqlite3.Connection | None = None

    @property
    def _is_memory(self) -> bool:
        return self._config.database == ":memory:"

    @property
    def dialect(self) -> str:
        return "sqlite"

    def _new_connection(self) -> sqlite3.Connection:
        database = self._config.database
        is_uri = database.startswith("file:")
        if not is_uri and database != ":memory:" and not os.path.exists(database):
            parent = Path(database).parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            database,
            check_same_thread=False,
            timeout=self._config.timeout_seconds,
            isolation_level=None,  # autocommit; explicit BEGIN for transactions
            uri=is_uri,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON;")
        return connection

    def connect(self) -> None:
        with self._lock:
            if self._shared is not None or self._pool is not None:
                return
            try:
                if self._is_memory:
                    self._shared = self._new_connection()
                else:
                    self._pool = ConnectionPool(
                        self._new_connection,
                        max_size=self._config.pool_size,
                        timeout_seconds=self._config.timeout_seconds,
                    )
                    self._pool.prewarm()
            except Exception as exc:
                raise ConnectionFailedError(
                    f"Failed to connect to SQLite ({self._config.database}): {exc}"
                ) from exc

    def disconnect(self) -> None:
        with self._lock:
            if self._shared is not None:
                try:
                    self._shared.close()
                finally:
                    self._shared = None
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close_all()
        self._local = threading.local()

    @property
    def is_connected(self) -> bool:
        return self._shared is not None or self._pool is not None

    @property
    def migration_url(self) -> str:
        """The SQLAlchemy URL Alembic should use for this database (PER-06).

        A second, short-lived connection for DDL. The adapter keeps owning the
        engine's connection, so migrating never interferes with a running worker.

        `:memory:` cannot be migrated this way: Alembic opens its own connection,
        and a second `:memory:` is a different, empty database. `Engine` refuses
        that combination rather than silently migrating nothing (T-04).
        """
        database = self._config.database
        if database == ":memory:":
            return "sqlite://"
        if database.startswith("file:"):
            joiner = "&" if "?" in database else "?"
            return f"sqlite:///{database}{joiner}uri=true"
        return f"sqlite:///{database}"

    def ping(self) -> bool:
        if not self.is_connected:
            return False
        try:
            self.execute("SELECT 1;")
            return True
        except Exception:
            return False

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        """A transactional scope that nests with savepoints.

        TRN-05 keeps the UDF, the state change, the history row and the timer
        writes in one commit, and the timer store opens a block of its own inside
        that. SQLite has no nested BEGIN, so an inner scope is a SAVEPOINT.

        A file-backed database checks a connection out of the pool for the scope;
        an outermost scope is the unit that returns it, so a write after the scope
        (the PER-03 failure log) lands on a different connection.
        """
        if not self.is_connected:
            self.connect()

        if self._is_memory:
            assert self._shared is not None
            with self._lock, self._scope_on(self._shared) as tx:
                yield tx
            return

        outermost = getattr(self._local, "depth", 0) == 0
        if outermost:
            assert self._pool is not None
            with self._pool.acquire() as conn:
                self._local.conn = conn
                try:
                    with self._scope_on(conn) as tx:
                        yield tx
                finally:
                    self._local.conn = None
            return

        assert self._pool is not None
        conn = getattr(self._local, "conn", None)
        if conn is None:            # pragma: no cover - defensive
            with self._pool.acquire() as scoped, self._scope_on(scoped) as tx:
                yield tx
            return
        with self._scope_on(conn) as tx:
            yield tx

    @contextmanager
    def _scope_on(self, conn: sqlite3.Connection) -> Iterator[Transaction]:
        depth = getattr(self._local, "depth", 0)
        self._local.depth = depth + 1
        outermost = depth == 0
        savepoint = f"sp_{depth}"

        with self._lock:
            if outermost:
                conn.execute("BEGIN IMMEDIATE;")
            else:
                conn.execute(f"SAVEPOINT {savepoint};")

            tx = SqliteTransaction(conn, self._lock)
            try:
                yield tx
                if outermost:
                    tx.commit()
                else:
                    conn.execute(f"RELEASE SAVEPOINT {savepoint};")
            except Exception:
                if outermost:
                    tx.rollback()
                else:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint};")
                raise
            finally:
                self._local.depth = depth
                tx._close()

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> QueryResult:
        """Run a statement, joining an open transaction scope on this thread."""
        if not self.is_connected:
            self.connect()

        active = getattr(self._local, "conn", None) or self._shared
        if active is not None:
            return self._execute_on(active, sql, params)

        assert self._pool is not None
        with self._pool.acquire() as conn:
            return self._execute_on(conn, sql, params)

    def _execute_on(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] | None,
    ) -> QueryResult:
        try:
            with self._lock:
                cursor = conn.cursor()
                if params is not None:
                    cursor.execute(sql, params)
                else:
                    cursor.execute(sql)
                rows = [dict(r) for r in cursor.fetchall()] if cursor.description else []
                return QueryResult(rows=rows, rowcount=cursor.rowcount, lastrowid=cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise ConstraintViolationError(str(exc)) from exc
        except sqlite3.OperationalError as exc:
            raise DatabaseError(str(exc)) from exc

    def fetch_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        res = self.execute(sql, params)
        return res.rows[0] if res.rows else None

    def fetch_all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self.execute(sql, params).rows
