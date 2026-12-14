"""PER-06: schema creation and migration, shipped INSIDE the package.

    from workflow_engine import migrate
    migrate(adapter)                 # upgrade to the latest revision
    current(adapter)                 # which revision is applied, if any
    downgrade(adapter)               # undo everything (tests, not production)

The migrations are package data: they live in ``workflow_engine/migrations`` and
are located with ``importlib.resources``, so a wheel install finds them even
though the caller never sees a ``migrations/`` directory. Alembic owns the DDL,
so revisions are recorded in the database's ``alembic_version`` table and a
later change is a new revision rather than an invisible edit.

Two rules a host application depends on:

* **An advisory lock during migrate.** Two deploys starting at once would race on
  the same DDL; PostgreSQL's ``pg_advisory_lock`` makes the second wait.
* **A version check at startup.** ``check_schema_version`` fails clearly when the
  database is not at the revision this release expects. Nothing migrates
  automatically: a surprise schema change in production is a bad failure mode.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from workflow_engine.db.adapter import DatabaseAdapter
from workflow_engine.db.errors import SchemaVersionError

#: Advisory-lock key for migrate. Any constant works; this one is "work".
_MIGRATION_LOCK_KEY = 0x776F726B


def migrations_dir() -> Path:
    """Where env.py and versions/ live, wherever the package is installed.

    `importlib.resources.files` works for a wheel, a zipimport and an editable
    install alike. A real Path is returned because Alembic needs a filesystem
    location; an installed wheel is unpacked, so that holds.
    """
    return Path(str(resources.files("workflow_engine"))) / "migrations"


def alembic_ini() -> Path:
    return Path(str(resources.files("workflow_engine"))) / "alembic.ini"


def expected_revision() -> str:
    """The revision this release of the package expects in the database."""
    from workflow_engine import SCHEMA_VERSION

    return SCHEMA_VERSION


@dataclass(frozen=True)
class MigrationResult:
    """What a migrate/downgrade call did."""

    from_revision: str | None
    to_revision: str | None
    dialect: str

    def __str__(self) -> str:
        return f"{self.from_revision or '<empty>'} -> {self.to_revision} ({self.dialect})"


def config_for(adapter: DatabaseAdapter, *, schema: str | None = None) -> Config:
    """An Alembic Config pointing at this adapter's database.

    `schema` goes in as `workflow_schema`, not into the URL: Alembic reads the
    URL through configparser, and a percent-encoded `options=` would raise
    "invalid interpolation syntax". env.py turns it into connect_args.
    """
    config = Config(str(alembic_ini()))
    config.set_main_option("script_location", str(migrations_dir()))
    config.set_main_option("sqlalchemy.url", adapter.migration_url)
    if schema:
        config.set_main_option("workflow_schema", schema)
        # Keeps alembic_version out of `public`, beside the engine's own tables.
        config.set_main_option("version_table_schema", schema)
    return config


def latest_revision() -> str | None:
    """The head revision on disk, without touching a database."""
    config = Config(str(alembic_ini()))
    config.set_main_option("script_location", str(migrations_dir()))
    return ScriptDirectory.from_config(config).get_current_head()


def migrate(adapter: DatabaseAdapter, *, schema: str | None = None) -> MigrationResult:
    """PER-06: bring the database up to the latest revision.

    Takes a PostgreSQL advisory lock first, so two deploys starting together
    migrate one after the other rather than racing on the same DDL. When a schema
    is named, it is created first, so a fresh database needs one command.
    """
    if not adapter.is_connected:
        adapter.connect()
    schema = schema or _schema_of(adapter)
    if schema:
        ensure_schema(adapter, schema)
    before = current(adapter)
    with _advisory_lock(adapter):
        command.upgrade(config_for(adapter, schema=schema), "head")
    return MigrationResult(before, current(adapter), adapter.dialect)


def ensure_schema(adapter: DatabaseAdapter, schema: str) -> None:
    """T-01: create the target schema when it does not exist yet.

    Validated, double-quoted identifier: schema names cannot be bound as query
    parameters in DDL, so this is the one place a name is interpolated. `public`
    always exists; no DDL is issued for it.
    """
    from workflow_engine.db.config import is_identifier

    if not is_identifier(schema):
        raise ValueError(f"invalid schema name: {schema!r}")
    if adapter.dialect != "postgresql" or schema == "public":
        return
    adapter.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')


def _schema_of(adapter: DatabaseAdapter) -> str | None:
    """The schema this adapter was configured with, if it exposes one."""
    config = getattr(adapter, "_config", None)
    return getattr(config, "schema", None)


def downgrade(adapter: DatabaseAdapter) -> MigrationResult:
    """Undo every revision. A test fixture, not a production operation."""
    if not adapter.is_connected:
        adapter.connect()
    before = current(adapter)
    with _advisory_lock(adapter):
        command.downgrade(config_for(adapter), "base")
    return MigrationResult(before, current(adapter), adapter.dialect)


class _advisory_lock:
    """A session-level PostgreSQL advisory lock; a no-op elsewhere.

    SQLite has no concurrent DDL to protect against and no such function, so the
    context manager is transparent there and one code path serves both. The lock
    is taken on the adapter's own connection, not Alembic's, so a worker starting
    mid-deploy waits and then finds the work already done.
    """

    def __init__(self, adapter: DatabaseAdapter) -> None:
        self._adapter = adapter
        self._held = False

    def __enter__(self) -> None:
        if self._adapter.dialect != "postgresql":
            return
        self._adapter.execute("SELECT pg_advisory_lock(:k)", {"k": _MIGRATION_LOCK_KEY})
        self._held = True

    def __exit__(self, *exc: object) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self._adapter.execute(
                "SELECT pg_advisory_unlock(:k)", {"k": _MIGRATION_LOCK_KEY}
            )
        except Exception:      # noqa: BLE001 - the lock dies with the session anyway
            pass


#: The tables this project owns, in drop order (children before parents).
OWNED_TABLES = (
    "workflow_definition_revision",
    "effect_outbox",
    "failed_attempt",
    "state_timer",
    "instance_history",
    "workflow_instance",
    "workflow_definition",
)


def reset(adapter: DatabaseAdapter) -> MigrationResult:
    """Drop everything this project created, then migrate to head.

    `downgrade()` is the normal way to undo, but it can only remove what Alembic
    recorded. A database left behind by an interrupted run, or by the pre-Alembic
    single-file schema, has tables and no ``alembic_version`` row, and then
    ``upgrade`` fails with DuplicateTable. This is the reliable "start again"
    used by tests and by ``workflow-engine reset``.
    """
    if not adapter.is_connected:
        adapter.connect()
    schema = _schema_of(adapter)
    if schema:
        ensure_schema(adapter, schema)
    # CASCADE is PostgreSQL-only; SQLite rejects it as a syntax error. The tables
    # are dropped children-first (OWNED_TABLES is ordered that way), so CASCADE is
    # not needed on SQLite. SQLite also needs foreign keys off while the parents
    # are removed from under the children.
    cascade = " CASCADE" if adapter.dialect == "postgresql" else ""
    if adapter.dialect == "sqlite":
        adapter.execute("PRAGMA foreign_keys = OFF")
    try:
        for table in OWNED_TABLES:
            adapter.execute(f"DROP TABLE IF EXISTS {table}{cascade}")
        adapter.execute("DROP TABLE IF EXISTS alembic_version")
    finally:
        if adapter.dialect == "sqlite":
            adapter.execute("PRAGMA foreign_keys = ON")
    result = migrate(adapter)
    return MigrationResult(from_revision=None, to_revision=result.to_revision,
                           dialect=adapter.dialect)


def current(adapter: DatabaseAdapter) -> str | None:
    """The revision applied to this database, or None if never migrated.

    `version_table_schema` is honoured, so a `schema=` deployment reads the
    revision from ITS alembic_version, not from a stale table in `public`.
    """
    schema = _schema_of(adapter)
    engine = create_engine(adapter.migration_url, future=True)
    try:
        with engine.connect() as connection:
            # configure() takes Alembic opts, not keyword arguments: the version
            # table's schema lives under `opts`.
            opts: dict = {}
            if schema:
                opts["version_table_schema"] = schema
            return MigrationContext.configure(connection, opts=opts).get_current_revision()
    finally:
        engine.dispose()


def schema_version(adapter: DatabaseAdapter) -> str | None:
    """The applied revision, for `workflow-engine check`."""
    return current(adapter)


def check_schema_version(adapter: DatabaseAdapter, *, require_migration: bool = True) -> str:
    """Refuse to run against a database this release does not understand.

    Called by `Engine` when it is handed a database. Being one revision behind is
    a clear, actionable error ("run workflow-engine migrate"), not a confusing
    failure halfway through a transition. Being one revision AHEAD means the
    application was not upgraded with the library, which is equally worth saying
    plainly.
    """
    applied = current(adapter)
    expected = expected_revision()

    if applied is None:
        if require_migration:
            raise SchemaVersionError(
                "the database has no workflow schema; run `workflow-engine migrate` "
                f"(this release expects revision {expected})",
                status="missing", applied=None, expected=expected,
            )
        return expected

    if applied == expected:
        return applied

    # T-15: only compare revisions numerically when both ARE numeric. Alembic
    # also supports hash-style revision ids; comparing those as -1/-1 used to
    # report every mismatch as "newer", which is actively misleading.
    if applied.isdigit() and expected.isdigit():
        applied_num, expected_num = int(applied), int(expected)
        if applied_num < expected_num:
            raise SchemaVersionError(
                f"database schema is at revision {applied}, but this release needs "
                f"{expected}; run `workflow-engine migrate`",
                status="older", applied=applied, expected=expected,
            )
        raise SchemaVersionError(
            f"database schema is at revision {applied}, which is NEWER than this "
            f"release understands ({expected}). Upgrade the workflow-engine package.",
            status="newer", applied=applied, expected=expected,
        )

    raise SchemaVersionError(
        f"cannot compare database revision {applied!r} with this release's "
        f"revision {expected!r}: at least one is not numeric. Check that the "
        f"database and the workflow-engine package belong together.",
        status="indeterminate", applied=applied, expected=expected,
    )
