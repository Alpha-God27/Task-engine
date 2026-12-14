"""Pytest fixtures for the corner-case levels.

H1: prefer a real PostgreSQL (triggers, SKIP LOCKED, lock ordering depend on it);
fall back to a real SQLite FILE so the same tests still exercise a real database
on a machine without a server. Never `:memory:` — a second connection or a
"restart" must see the same rows.
"""

from __future__ import annotations


import pytest

from workflow_engine.db import create_db_adapter
from workflow_engine.db.errors import DriverNotInstalledError
from workflow_engine.db.migrations import reset
from workflow_engine.db.settings import load_settings


def _postgres_available() -> tuple[bool, str]:
    settings = load_settings()
    if not settings.has_database:
        return False, "DATABASE_URL not set"
    if not settings.database_url.startswith(("postgres", "postgresql")):
        return False, "DATABASE_URL is not a postgres url"
    try:
        adapter = create_db_adapter(settings.database_url)
        adapter.connect()
    except DriverNotInstalledError as exc:
        return False, f"driver missing: {exc}"
    except Exception as exc:                      # noqa: BLE001
        return False, f"cannot connect: {type(exc).__name__}"
    try:
        return bool(adapter.ping()), "ok"
    finally:
        adapter.disconnect()


@pytest.fixture
def db_adapter(tmp_path):
    """A real database with this project's schema, reset to empty.

    PostgreSQL when reachable (each test starts from a clean schema), otherwise a
    SQLite file under tmp_path.
    """
    ok, _why = _postgres_available()
    if ok:
        adapter = create_db_adapter(load_settings().database_url)
        adapter.connect()
        reset(adapter)
        try:
            yield adapter
        finally:
            adapter.disconnect()
        return

    from workflow_engine.db.config import DBConfig
    from workflow_engine.db.migrations import migrate

    path = tmp_path / "level.db"
    adapter = create_db_adapter(DBConfig(driver="sqlite", database=str(path)))
    adapter.connect()
    migrate(adapter)
    try:
        yield adapter
    finally:
        adapter.disconnect()


@pytest.fixture
def db_stores(db_adapter):
    """(adapter, instance_store, timer_store) over the same real database."""
    from workflow_engine.instances.postgres import PostgresInstanceStore
    from workflow_engine.instances.postgres_timers import PostgresTimerStore

    return db_adapter, PostgresInstanceStore(db_adapter), PostgresTimerStore(db_adapter)


@pytest.fixture
def db_engine(db_adapter):
    """An Engine backed by the real database, with the corner-case UDF library."""
    from workflow_engine.engine import Engine
    from workflow_engine.schema import load_definition
    from workflow_engine.versioning.postgres import PostgresDefinitionStore

    from tests.corner_cases.harness import FakeClock, udf_library

    from workflow_engine.instances.postgres import PostgresInstanceStore
    from workflow_engine.instances.postgres_timers import PostgresTimerStore

    reg, seen = udf_library()
    engine = Engine.build(
        definitions=PostgresDefinitionStore(db_adapter),
        store=PostgresInstanceStore(db_adapter),
        timers=PostgresTimerStore(db_adapter),
        registry=reg,
        clock=FakeClock(),
        loader=load_definition,
    )
    engine._corner_seen = seen          # type: ignore[attr-defined]
    return engine


def pytest_report_header(config):
    ok, why = _postgres_available()
    return f"corner cases: database = {'postgresql' if ok else 'sqlite file'} ({why})"
