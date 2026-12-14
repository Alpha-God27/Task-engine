"""The host application's view of configuration.

`Config` is a *builder*, not a second way to construct an engine. It turns the
three things a host actually has — a DSN (or its own pool), a schema name and a
few policies — into the stores `Engine.build()` already takes. There is exactly
one engine constructor; `Config` only fills in the adapters.

    engine = Engine(Config(dsn=os.environ["DATABASE_URL"], schema="workflow"))

The DSN falls back to `WORKFLOW_DATABASE_URL`, then `DATABASE_URL`. With neither,
the engine uses the in-memory adapters: nothing connects, nothing is created.

Deliberately absent: no `auto_migrate`. A package that changes your schema when
you import it is a package you cannot trust in production. Run
`workflow-engine migrate`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from workflow_engine.db.config import DBConfig
from workflow_engine.instances.service import DEFAULT_MAX_CTX_BYTES

#: Where the DSN comes from, in order. The first non-empty wins.
DSN_ENV_VARS = ("WORKFLOW_DATABASE_URL", "DATABASE_URL")


def resolve_dsn(explicit: str | None = None, environ: Mapping[str, str] | None = None) -> str | None:
    """The DSN, or None when the host has not configured a database at all.

    Order: an explicit value, then WORKFLOW_DATABASE_URL, then DATABASE_URL. When
    `environ` is omitted the real environment wins and `.env` is used as a
    fallback (through `load_settings`), so a developer running locally and a
    container with plain env vars get the same answer. Pass `environ` to make the
    lookup hermetic in a test.
    """
    if explicit:
        return explicit
    env = os.environ if environ is None else environ
    for name in DSN_ENV_VARS:
        value = env.get(name)
        if value:
            return value
    if environ is None:
        # No env var: fall back to .env, the same file load_settings reads, so
        # `workflow-engine migrate` and `Engine(Config())` cannot disagree.
        from workflow_engine.db.settings import load_settings

        return load_settings().database_url
    return None


@dataclass(frozen=True)
class Config:
    """Everything the engine needs, as the host application sees it."""

    #: postgresql://user:pw@host:5432/db, or sqlite:///path.db.
    #:
    #: None does NOT automatically mean "read the environment": an explicit
    #: `Config()` must not silently adopt a production DSN from a stray .env or a
    #: shell variable. Pass `env_fallback=True` to opt into
    #: WORKFLOW_DATABASE_URL / DATABASE_URL / .env, which is what the CLI does.
    dsn: str | None = None
    #: Consult the environment when `dsn` is None. Off by default on purpose.
    env_fallback: bool = False
    #: A dedicated PostgreSQL schema, so this library's tables never collide with
    #: the host's. None leaves them in the default search_path. SQLite ignores it.
    schema: str | None = None
    #: Maximum connections this engine opens. The scheduler and web app should not
    #: be given the same connection; each process builds its own Engine.
    pool_size: int = 5
    #: How long to wait for a free connection before giving up.
    pool_timeout_seconds: float = 30.0
    #: A host-owned pool. Returns a connection, or a context manager yielding one.
    #: When set, `dsn` is used only for migrations, never for connecting.
    connection_factory: Callable[[], Any] | None = field(default=None, compare=False)
    #: INS-07: refuse a ctx larger than this many bytes.
    ctx_max_bytes: int = DEFAULT_MAX_CTX_BYTES
    #: PER-07: redact ctx snapshots older than this. None keeps them forever.
    history_retention_days: int | None = None
    #: SEC-05 / D-02: dotted field paths masked in stored history snapshots.
    #: The live ctx is never masked. Empty means "mask nothing".
    mask_fields: tuple[str, ...] = ()
    #: The replacement for a masked field.
    mask_marker: str = "***"
    #: Replace with a SHA-256 hash instead of the marker.
    mask_hash: bool = False
    #: Reported in history/diagnostics, so one scheduler among several is findable.
    worker_id: str = "scheduler"
    timer_max_attempts: int = 3
    #: TIM-09: after this long a claimed timer is considered abandoned.
    timer_stale_seconds: float = 300.0
    #: TIM-11: injectable clock. None uses the wall clock.
    clock: Callable[[], datetime] | None = None
    #: The UDF registry the host populated with @register_udf.
    registry: Any = None
    #: The callback registry the host populated with @register_callback. Needed
    #: only if a definition names callbacks in before/after/on_enter/on_exit.
    callbacks: Any = None

    #: Verify the database is at this release's schema revision at startup.
    #: False skips the check (a migration container that is about to upgrade).
    check_schema: bool = True

    # ------------------------------------------------------------- resolution
    def __post_init__(self) -> None:
        # Validate eagerly: a bad value should fail at construction, not on the
        # first query three layers deep.
        if self.dsn is not None and not self.dsn.strip():
            raise ValueError("dsn is empty; pass a URL or leave it as None")
        if self.pool_size < 1:
            raise ValueError(f"pool_size must be at least 1, got {self.pool_size}")
        if self.ctx_max_bytes < 1:
            raise ValueError(f"ctx_max_bytes must be positive, got {self.ctx_max_bytes}")
        if self.schema is not None:
            if not self.schema or not _is_identifier(self.schema):
                raise ValueError(
                    f"schema must be a plain SQL identifier "
                    f"(letters, digits, underscore), got {self.schema!r}"
                )

    @property
    def resolved_dsn(self) -> str | None:
        """The DSN to use: explicit, or the environment when opted in."""
        if self.dsn:
            return self.dsn
        if self.env_fallback:
            return resolve_dsn(None)
        return None

    @property
    def has_database(self) -> bool:
        return self.resolved_dsn is not None

    def db_config(self) -> DBConfig:
        """The DBConfig the adapters take."""
        dsn = self.resolved_dsn
        if dsn is None:
            return DBConfig(driver="sqlite", database=":memory:")
        return DBConfig.from_url(
            dsn,
            schema=self.schema,
            pool_size=self.pool_size,
            timeout_seconds=self.pool_timeout_seconds,
            connection_factory=self.connection_factory,
        )

    # -------------------------------------------------------------- building
    def build_engine(self) -> Any:
        """Construct the Engine this configuration describes."""
        from workflow_engine.engine import Engine

        reg = self.registry
        if reg is None:
            from workflow_engine.udf.registry import default_registry

            reg = default_registry

        if not self.has_database:
            return Engine.build(
                registry=reg,
                clock=self.clock,
                worker_id=self.worker_id,
                timer_max_attempts=self.timer_max_attempts,
                timer_stale_seconds=self.timer_stale_seconds,
                history_retention_days=self.history_retention_days,
                max_ctx_bytes=self.ctx_max_bytes,
                callbacks=self.callbacks,
                mask_fields=self.mask_fields,
                mask_marker=self.mask_marker,
                mask_hash=self.mask_hash,
            )

        from workflow_engine.db import create_db_adapter
        from workflow_engine.instances.postgres import SqlInstanceStore
        from workflow_engine.instances.postgres_timers import SqlTimerStore
        from workflow_engine.schema import load_definition
        from workflow_engine.versioning.postgres import SqlDefinitionStore

        adapter = create_db_adapter(self.db_config())
        adapter.connect()

        if self.check_schema:
            # Refuse to run against a schema this release does not understand,
            # rather than failing halfway through a transition. Nothing migrates
            # here: a surprise schema change in production is a bad failure mode.
            from workflow_engine.db.migrations import check_schema_version

            try:
                check_schema_version(adapter)
            except Exception:
                adapter.disconnect()
                raise

        engine = Engine.build(
            definitions=SqlDefinitionStore(adapter),
            store=SqlInstanceStore(adapter),
            timers=SqlTimerStore(adapter, max_attempts=self.timer_max_attempts),
            registry=reg,
            clock=self.clock,
            loader=load_definition,
            worker_id=self.worker_id,
            timer_max_attempts=self.timer_max_attempts,
            timer_stale_seconds=self.timer_stale_seconds,
            history_retention_days=self.history_retention_days,
            max_ctx_bytes=self.ctx_max_bytes,
            callbacks=self.callbacks,
            mask_fields=self.mask_fields,
            mask_marker=self.mask_marker,
            mask_hash=self.mask_hash,
        )
        # The Engine does not close a connection it was handed, so remember the
        # adapter here: `engine.close()` releases the pool.
        engine.adapter = adapter
        return engine


def _is_identifier(value: str) -> bool:
    from workflow_engine.db.config import is_identifier

    return is_identifier(value)
