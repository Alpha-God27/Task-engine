"""Fixtures for testing YOUR workflows (API-01 / TST).

A host application's tests need three things the engine does not ship by default:
a clock they control, an engine that needs no database, and — when they do want a
database — one that will not touch their real one.

    from workflow_engine.testing import FakeClock, in_memory_engine, temporary_schema

    def test_my_workflow():
        clock = FakeClock()
        engine = in_memory_engine(clock=clock)
        engine.deploy(my_definition)
        ...
        clock.advance(days=7)          # a timer becomes due

If you use pytest, `workflow_engine.testing.pytest_plugin` gives you `wf_clock`
and `wf_engine` fixtures for free. Backed by a real database instead:

    def test_against_postgres(temporary_schema):
        engine = temporary_schema(schema="wf_test")   # dropped afterwards

Nothing here connects to anything unless you ask it to.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

__all__ = [
    "FakeClock",
    "in_memory_engine",
    "temporary_schema",
    "make_definition",
    "fixed_registry",
]

DEFAULT_START = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


class FakeClock:
    """TIM-11: a clock a test moves by hand.

    The engine takes its notion of "now" from a callable, so injecting this is
    how you make a P7D timer come due without waiting a week.
    """

    def __init__(self, start: datetime = DEFAULT_START) -> None:
        if start.tzinfo is None:
            raise ValueError("FakeClock needs an aware datetime (UTC), not a naive one")
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        """advance(days=1, hours=2, seconds=30) moves time forward."""
        self.now += timedelta(**kwargs)
        return self.now

    def set(self, when: datetime) -> datetime:
        if when.tzinfo is None:
            raise ValueError("FakeClock needs an aware datetime (UTC)")
        self.now = when
        return self.now

    def jump_back(self, **kwargs: float) -> datetime:
        """Walk time backwards, to simulate a skewed worker."""
        self.now -= timedelta(**kwargs)
        return self.now


def in_memory_engine(
    *,
    clock: Callable[[], datetime] | None = None,
    registry: Any = None,
    roles: Any = None,
) -> Any:
    """An Engine backed by in-memory stores: no database, no setup.

    Every store is the same implementation the database adapters are tested
    against, so a workflow that passes here behaves the same on PostgreSQL.
    """
    from workflow_engine.engine import Engine
    from workflow_engine.udf.registry import UdfRegistry

    return Engine.build(
        registry=registry if registry is not None else UdfRegistry(),
        clock=clock,
        roles=roles,
    )


def fixed_registry(**udfs: str) -> Any:
    """A registry where each UDF returns a fixed target state.

    `fixed_registry(go="Done", retry="Start")` — convenient for a definition whose
    transitions name those UDFs.
    """
    from workflow_engine.udf.registry import UdfRegistry

    reg = UdfRegistry()
    for name, target in udfs.items():
        reg.register(name)(_constant(target))
    return reg


def _constant(target: str) -> Callable[..., str]:
    def udf(ctx: Mapping[str, Any], engine: Any) -> str:
        return target

    udf.__name__ = f"returns_{target}"
    return udf


def make_definition(
    name: str = "Test",
    *,
    version: int = 1,
    states: list[dict[str, Any]] | None = None,
    transitions: list[dict[str, Any]] | None = None,
    relations: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A minimal valid definition, so a test can override only what it cares about.

    The default is Start -> Done, fired by the UDF `go`.
    """
    body: dict[str, Any] = {
        "name": name,
        "version": version,
        "states": states or [
            {"name": "Start", "is_start_state": True},
            {"name": "Done", "is_end_state": True, "outcome": "done"},
        ],
        "transitions": transitions or [
            {
                "from": ["Start"], "targets": ["Done"], "udf": "go",
                "trigger": "manual", "action": "go", "allowedRoles": ["user"],
            }
        ],
    }
    if relations:
        body["relations"] = relations
    return body


@contextmanager
def temporary_schema(
    dsn: str | None = None,
    *,
    schema: str = "wf_test",
    migrations: bool = True,
) -> Iterator[Any]:
    """An Engine on a throwaway PostgreSQL schema, dropped when the block exits.

    Keeps a test off the application's real tables: everything lives in `schema`
    and is removed afterwards. `dsn` defaults to WORKFLOW_DATABASE_URL then
    DATABASE_URL; without either this raises rather than silently using memory,
    because a test that asked for a database and got memory is a false pass.

    Use as a context manager:

        with temporary_schema("postgresql://...", schema="wf_test") as engine:
            ...
    """
    from workflow_engine.config import resolve_dsn

    resolved = resolve_dsn(dsn)
    if not resolved:
        raise RuntimeError(
            "temporary_schema needs a PostgreSQL DSN (pass one, or set "
            "WORKFLOW_DATABASE_URL / DATABASE_URL)"
        )
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig

    admin = create_db_adapter(DBConfig.from_url(resolved))
    admin.connect()
    try:
        admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.execute(f"CREATE SCHEMA {schema}")
        if migrations:
            from workflow_engine.db.migrations import migrate

            # search_path puts the tables AND alembic_version inside the schema
            migrate(
                create_db_adapter(
                    DBConfig.from_url(resolved, schema=schema)
                )
            )
    finally:
        admin.disconnect()

    engine = _engine_on_schema(resolved, schema)
    try:
        yield engine
    finally:
        engine.close()
        cleanup = create_db_adapter(DBConfig.from_url(resolved))
        cleanup.connect()
        try:
            cleanup.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        finally:
            cleanup.disconnect()


def _engine_on_schema(dsn: str, schema: str) -> Any:
    from workflow_engine.config import Config
    from workflow_engine.engine import Engine

    return Engine(Config(dsn=dsn, schema=schema))
