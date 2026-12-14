"""PostgreSQL Database Adapter implementing DatabaseAdapter protocol.

Supports psycopg (v3) and psycopg2 with connection pooling, dictionary rows,
savepoints, and row-level locking (FOR UPDATE SKIP LOCKED).
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Iterator

from workflow_engine.db.adapter import QueryResult, Transaction
from workflow_engine.db.config import DBConfig
from workflow_engine.db.errors import (
    ConnectionFailedError,
    ConstraintViolationError,
    DatabaseError,
    DriverNotInstalledError,
    LockAcquisitionError,
    TransactionError,
)
from workflow_engine.db.pool import CallbackPool, ConnectionPool

# Detect available postgres drivers
try:
    import psycopg
    from psycopg.rows import dict_row
    _PSYCOPG_VERSION = 3
except ImportError:
    try:
        import psycopg2 as psycopg
        import psycopg2.extras
        _PSYCOPG_VERSION = 2
    except ImportError:
        psycopg = None  # type: ignore
        _PSYCOPG_VERSION = 0

# Convert :name to %(name)s for psycopg if needed
_NAMED_TO_PYFORMAT = re.compile(r"(?<!:):([a-zA-Z0-9_]+)")


def _format_sql_and_params(
    sql: str, params: Sequence[Any] | Mapping[str, Any] | None
) -> tuple[str, Any]:
    if params is None:
        return sql, None
    if isinstance(params, Mapping):
        # Convert :name to %(name)s
        formatted_sql = _NAMED_TO_PYFORMAT.sub(r"%(\1)s", sql)
        return formatted_sql, dict(params)
    return sql, list(params)


def _run_query(
    conn: Any, sql: str, params: Sequence[Any] | Mapping[str, Any] | None
) -> QueryResult:
    sql, formatted_params = _format_sql_and_params(sql, params)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, formatted_params)
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            return QueryResult(rows=rows, rowcount=cur.rowcount, lastrowid=None)
    except Exception as exc:
        msg = str(exc)
        err_name = type(exc).__name__
        if "UniqueViolation" in err_name or "ForeignKeyViolation" in err_name or "CheckViolation" in err_name:
            raise ConstraintViolationError(msg) from exc
        raise DatabaseError(msg) from exc


def _execute_on(
    conn: Any, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None
) -> QueryResult:
    return _run_query(conn, sql, params)


class PostgresTransaction:
    """Active transaction on a PostgreSQL connection."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._active = True

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> QueryResult:
        if not self._active:
            raise TransactionError("Transaction is already closed")
        sql, formatted_params = _format_sql_and_params(sql, params)
        try:
            return _run_query(self._conn, sql, formatted_params)
        except (ConstraintViolationError, DatabaseError):
            raise

    def fetch_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        res = self.execute(sql, params)
        return res.rows[0] if res.rows else None

    def fetch_all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self.execute(sql, params).rows

    def commit(self) -> None:
        if not self._active:
            raise TransactionError("Transaction is already closed")
        try:
            self._conn.commit()
        except Exception as exc:
            self._map_and_raise(exc)

    def rollback(self) -> None:
        if not self._active:
            return
        try:
            self._conn.rollback()
        except Exception as exc:
            self._map_and_raise(exc)

    def savepoint(self, name: str) -> None:
        self.execute(f"SAVEPOINT {name};")

    def rollback_to_savepoint(self, name: str) -> None:
        self.execute(f"ROLLBACK TO SAVEPOINT {name};")

    def _close(self) -> None:
        self._active = False

    def _map_and_raise(self, exc: Exception) -> None:
        msg = str(exc)
        err_name = type(exc).__name__
        if "UniqueViolation" in err_name or "ForeignKeyViolation" in err_name or "CheckViolation" in err_name:
            raise ConstraintViolationError(msg) from exc
        if "LockNotAvailable" in err_name or "DeadlockDetected" in err_name:
            raise LockAcquisitionError(msg) from exc
        raise DatabaseError(msg) from exc


class PostgresDatabaseAdapter:
    """PostgreSQL adapter adhering to DatabaseAdapter protocol.

    Connections are POOLED and each transaction scope checks one out, so the
    engine no longer borrows one shared connection for its whole life:

    * PER-03 works for real. The failed-attempt write runs after the transaction
      has been returned to the pool, so it takes a different connection and cannot
      be undone by the rollback — it no longer depends on autocommit being flipped
      back at the right moment.
    * Several workers may share one adapter (TIM-06): each scheduler tick checks a
      connection out of the pool rather than racing on a single one.

    `connection_factory` lets the host application lend its own pool. The callable
    returns a connection, or a context manager yielding one (the common case);
    either way the engine never closes a connection it did not create.
    """

    def __init__(self, config: DBConfig) -> None:
        self._config = config
        self._pool: ConnectionPool | CallbackPool | None = None
        # Per-thread scope state. A transaction must stay on ONE connection, so
        # nested scopes reuse the connection the outermost scope checked out;
        # asking the pool again would hand out a different one.
        self._local = threading.local()

    @property
    def dialect(self) -> str:
        return "postgresql"

    def _new_connection(self) -> Any:
        """Open one raw connection, honouring `search_path` for a private schema."""
        conn_kwargs: dict[str, Any] = {
            "host": self._config.host,
            "port": self._config.port,
            "dbname": self._config.database,
            "connect_timeout": int(self._config.timeout_seconds),
        }
        if self._config.user:
            conn_kwargs["user"] = self._config.user
        if self._config.password:
            conn_kwargs["password"] = self._config.password
        # A dedicated schema keeps this library's tables out of the host's way.
        if self._config.schema:
            conn_kwargs["options"] = f"-c search_path={self._config.schema},public"

        if _PSYCOPG_VERSION == 3:
            conn_kwargs["row_factory"] = dict_row
            conn_kwargs["autocommit"] = True
            return psycopg.connect(**conn_kwargs)
        connection = psycopg.connect(
            cursor_factory=psycopg2.extras.RealDictCursor, **conn_kwargs
        )
        connection.autocommit = True
        return connection

    def connect(self) -> None:
        if _PSYCOPG_VERSION == 0 or psycopg is None:
            raise DriverNotInstalledError(
                "PostgreSQL driver is not installed. Install psycopg (v3) or psycopg2: 'uv add psycopg'"
            )

        if self._pool is not None:
            return

        if self._config.connection_factory is not None:
            pool: ConnectionPool | CallbackPool = CallbackPool(
                self._config.connection_factory
            )
        else:
            pool = ConnectionPool(
                self._new_connection,
                max_size=self._config.pool_size,
                timeout_seconds=self._config.timeout_seconds,
            )
        try:
            # Connect eagerly and keep the connection: a bad DSN must fail at
            # connect(), not on the first query.
            pool.prewarm()
        except Exception as exc:
            raise ConnectionFailedError(
                f"Failed to connect to PostgreSQL at {self._config.host}:"
                f"{self._config.port}/{self._config.database}: {exc}"
            ) from exc
        self._pool = pool

    def disconnect(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.close_all()
        self._local = threading.local()

    @property
    def migration_url(self) -> str:
        """The SQLAlchemy URL Alembic should use for this database (PER-06).

        A second, short-lived connection for DDL. The adapter keeps owning the
        engine's connection, so migrating never interferes with a running worker.

        Note: the schema is NOT encoded here. Alembic runs this URL through
        `configparser`, which treats `%` as interpolation, so a percent-encoded
        `options=` parameter raises "invalid interpolation syntax". The schema is
        applied through `migration_connect_args()` instead.
        """
        from urllib.parse import quote

        user = quote(self._config.user or "", safe="")
        password = quote(self._config.password or "", safe="")
        credentials = f"{user}:{password}@" if user else ""
        return (
            f"postgresql+psycopg://{credentials}"
            f"{self._config.host}:{self._config.port}/{self._config.database}"
        )

    def migration_connect_args(self) -> dict[str, Any]:
        """psycopg options for the DDL connection, including `search_path`.

        Without this a `schema=` deployment would create its tables in `public`
        and never find them at runtime.
        """
        if not self._config.schema:
            return {}
        return {"options": f"-c search_path={self._config.schema},public"}

    @property
    def is_connected(self) -> bool:
        return self._pool is not None

    def ping(self) -> bool:
        if self._pool is None:
            return False
        try:
            with self._pool.acquire() as connection:
                with connection.cursor() as cur:
                    cur.execute("SELECT 1")
            return True
        except Exception:
            return False

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        """A transactional scope on a connection of its own.

        TRN-05 requires the UDF, the state change, the history row and the timer
        writes to commit together. The timer store legitimately wants its own
        atomic block inside that, so an inner `transaction()` becomes a SAVEPOINT
        on the SAME connection (PostgreSQL cannot nest transactions, and asking
        the pool for a second connection would break atomicity).

        An outermost scope checks a connection out of the pool and returns it on
        exit, which is what lets a write AFTER the scope (the PER-03 failure log)
        land on a different connection.
        """
        if self._pool is None:
            self.connect()
        assert self._pool is not None

        depth = getattr(self._local, "depth", 0)
        outermost = depth == 0

        if outermost:
            with self._pool.acquire() as conn:
                self._local.conn = conn
                self._local.depth = 1
                try:
                    with self._run_scope(conn) as tx:
                        yield tx
                finally:
                    self._local.depth = 0
                    self._local.conn = None
            return

        # nested: same connection, savepoint
        conn = getattr(self._local, "conn", None)
        self._local.depth = depth + 1
        try:
            with self._run_scope(conn, savepoint=f"sp_{depth}") as tx:
                yield tx
        finally:
            self._local.depth = depth

    @contextmanager
    def _run_scope(self, conn: Any, *, savepoint: str | None = None) -> Iterator[Transaction]:
        """Begin/commit (or savepoint) one scope on a known connection."""
        outermost = savepoint is None
        if outermost:
            conn.autocommit = False
        else:
            conn.execute(f"SAVEPOINT {savepoint};")

        tx = PostgresTransaction(conn)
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
            if outermost:
                conn.autocommit = True
            tx._close()

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> QueryResult:
        """Run outside a transaction, on a connection checked out for just this call.

        If a transaction scope is open on this thread, the statement joins it: a
        read inside a scope must see that scope's uncommitted writes, and opening a
        second connection would either deadlock or read stale data.
        """
        if self._pool is None:
            self.connect()
        assert self._pool is not None

        active = getattr(self._local, "conn", None)
        if active is not None:
            return _execute_on(active, sql, params)

        with self._pool.acquire() as connection:
            return _execute_on(connection, sql, params)

    def fetch_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        res = self.execute(sql, params)
        return res.rows[0] if res.rows else None

    def fetch_all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        return self.execute(sql, params).rows
