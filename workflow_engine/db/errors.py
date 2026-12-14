"""Typed errors for database and connection adapters (API-04)."""

from __future__ import annotations


class DatabaseError(Exception):
    """Base class for all database and adapter errors."""


class ConnectionFailedError(DatabaseError):
    """Connection to database could not be established or was dropped.

    Deliberately NOT called ConnectionError: db.postgres and db.sqlite import
    this name into their own module scope, where a same-named class would shadow
    the builtin ConnectionError and silently change what `except ConnectionError`
    catches.
    """


class TransactionError(DatabaseError):
    """An error occurred during transaction management (commit, rollback, savepoint)."""


class LockAcquisitionError(DatabaseError):
    """Failed to acquire a row-level or table-level lock (e.g. timeout or deadlock)."""


class RecordNotFoundError(DatabaseError):
    """Expected database record was not found."""


class ConstraintViolationError(DatabaseError):
    """A database constraint (unique, foreign key, check) was violated."""


class DriverNotInstalledError(DatabaseError):
    """The required database driver (e.g. psycopg) is not installed."""


class ConfigError(DatabaseError):
    """The configuration describes a combination the engine cannot honour safely.

    Raised eagerly (for example `migrate_schema=True` against an in-memory SQLite
    database) rather than failing halfway through a transition.
    """


class SchemaVersionError(DatabaseError):
    """The database schema is not the revision this release expects.

    Lives here rather than in db.migrations so importing the package does not pull
    in Alembic and SQLAlchemy just to make this name available.

    `status` is one of:
      * ``"missing"``       — no schema at all
      * ``"older"``         — behind this release; run migrate
      * ``"newer"``         — ahead of this release; upgrade the package
      * ``"indeterminate"`` — the revisions cannot be compared numerically
    """

    def __init__(self, message: str, *, status: str = "older",
                 applied: str | None = None, expected: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.applied = applied
        self.expected = expected
