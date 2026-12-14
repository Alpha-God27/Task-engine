"""Database adapter ports and protocols (Adapter Pattern).

This module defines the Target/Port interfaces that decouple application
services and workers from concrete database drivers and libraries.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class QueryResult:
    """Standardized result returned by query execution."""

    rows: list[dict[str, Any]]
    rowcount: int = 0
    lastrowid: Any | None = None

    def __iter__(self):
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)


@runtime_checkable
class Transaction(Protocol):
    """Protocol for an active database transaction."""

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> QueryResult:
        """Execute a query within this transaction."""
        ...

    def fetch_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Fetch a single record or None."""
        ...

    def fetch_all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Fetch all matching records."""
        ...

    def commit(self) -> None:
        """Commit this transaction."""
        ...

    def rollback(self) -> None:
        """Rollback this transaction."""
        ...

    def savepoint(self, name: str) -> None:
        """Create a savepoint."""
        ...

    def rollback_to_savepoint(self, name: str) -> None:
        """Rollback to a named savepoint."""
        ...


@runtime_checkable
class DatabaseAdapter(Protocol):
    """The Database Adapter Port (Adapter Pattern).

    The application engine and workers interact with the database exclusively
    through this interface, insulating the domain from concrete database drivers.
    """

    @property
    def dialect(self) -> str:
        """Database dialect identifier ('postgresql' or 'sqlite')."""
        ...

    def connect(self) -> None:
        """Establish connection(s) to the database."""
        ...

    def disconnect(self) -> None:
        """Close connection(s) and release pooled resources."""
        ...

    @property
    def is_connected(self) -> bool:
        """Whether the adapter currently holds an active connection."""
        ...

    def ping(self) -> bool:
        """Health check verifying database connectivity and responsiveness (OPS-06)."""
        ...

    def transaction(self) -> AbstractContextManager[Transaction]:
        """Context manager yielding a transactional scope that auto-commits on
        normal exit or auto-rolls back on exception.
        """
        ...

    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> QueryResult:
        """Execute a statement outside an explicit transaction (autocommit mode)."""
        ...

    def fetch_one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Execute and fetch a single record outside an explicit transaction."""
        ...

    def fetch_all(self, sql: str, params: Sequence[Any] | Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute and fetch all records outside an explicit transaction."""
        ...
