"""Database connection configuration and URL parsing."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse


def is_identifier(value: str) -> bool:
    """A plain SQL identifier, safe to quote with double quotes.

    ASCII letters, digits and underscores; must not start with a digit; at most
    63 characters (PostgreSQL's identifier limit). This is deliberately stricter
    than "whatever the server accepts", because it guards DDL and GRANT
    statements that cannot be parameterised.
    """
    if not isinstance(value, str) or not value or len(value) > 63:
        return False
    if value[0].isdigit():
        return False
    return all(c.isascii() and (c.isalnum() or c == "_") for c in value)


def _sqlite_path_from_url(url: str, parsed: Any) -> str:
    """Resolve a SQLite SQLAlchemy URL to the path sqlite3 should open.

    Kept as a module function so the rules are unit-testable without constructing
    a DBConfig. `parsed` is accepted for symmetry with the caller, but the raw
    URL is authoritative: urlparse() normalises `////` in a way that loses the
    distinction between an absolute path and a relative one.
    """
    if not url.startswith("sqlite:///"):
        return ":memory:"
    remainder = url[len("sqlite:///"):]
    # A SQLite URI ("file:...?mode=memory&cache=shared") keeps its query string:
    # sqlite3 parses it itself when opened with uri=True.
    if remainder.startswith("file:"):
        return remainder
    path = unquote(remainder.split("?", 1)[0])
    if path in ("", ":memory:"):
        return ":memory:"
    if path.startswith("~"):
        path = os.path.expanduser(path)
    return path


@dataclass(frozen=True)
class DBConfig:
    """Configuration for a database connection or pool."""

    driver: str = "sqlite"  # "postgres" or "sqlite"
    host: str = "localhost"
    port: int = 5432
    database: str = ":memory:"
    user: str | None = None
    password: str | None = None
    pool_size: int = 5
    max_overflow: int = 10
    timeout_seconds: float = 30.0
    options: dict[str, Any] | None = None
    #: A dedicated PostgreSQL schema for this library's tables, so they never
    #: collide with the host application's own tables. None means the default
    #: search_path (`public`); SQLite has no schemas and ignores it.
    schema: str | None = None
    #: A host-owned pool, lent to the engine. The callable returns a connection,
    #: or a context manager yielding one. When set, `dsn`/credentials are unused
    #: for connecting (they are still used for migrations, which need a URL).
    connection_factory: Callable[[], Any] | None = field(default=None, compare=False)

    @classmethod
    def from_url(cls, url: str, **overrides: Any) -> DBConfig:
        """Parse a database connection URL into a DBConfig.

        `overrides` (schema, pool_size, connection_factory, ...) win over anything
        the URL implies, so `DBConfig.from_url(dsn, schema="workflow")` is one
        unambiguous call.
        """
        if not url:
            return cls(**overrides)

        parsed = urlparse(url)
        scheme = parsed.scheme.lower()

        if scheme in ("postgres", "postgresql", "postgresql+psycopg", "postgresql+psycopg2"):
            driver = "postgres"
            database = parsed.path.lstrip("/") if parsed.path else "workflow_engine"
            port = parsed.port or 5432
            host = parsed.hostname or "localhost"
            user = unquote(parsed.username) if parsed.username else None
            password = unquote(parsed.password) if parsed.password else None
            query_opts = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            base = dict(
                driver=driver,
                host=host,
                port=port,
                database=database,
                user=user,
                password=password,
                options=query_opts or None,
            )
            return cls(**{**base, **overrides})

        if scheme == "sqlite":
            driver = "sqlite"
            # SQLAlchemy's SQLite URL forms, resolved explicitly so absolute,
            # relative, Windows and URI paths all land where the caller expects:
            #
            #   sqlite://            -> an in-memory database
            #   sqlite:///:memory:   -> an in-memory database
            #   sqlite:///rel.db     -> rel.db (relative to the process cwd)
            #   sqlite:////abs.db    -> /abs.db (absolute)
            #   sqlite:///C:/x.db    -> C:/x.db (Windows absolute)
            #   sqlite:///file:...?mode=memory&cache=shared  -> a URI database
            #
            # urlparse() keeps the leading slash for `////`, so simply lstrip()-ing
            # it (the old code) turned an absolute path into a relative one.
            database = _sqlite_path_from_url(url, parsed)
            query_opts = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            return cls(
                **{
                    "driver": driver,
                    "database": database,
                    "options": query_opts or None,
                    **overrides,
                }
            )

        raise ValueError(f"Unsupported database scheme: '{scheme}'. Use postgresql:// or sqlite://")
