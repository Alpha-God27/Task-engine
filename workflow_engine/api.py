"""The module-level functions API-02 names, and the Config/database helpers.

These live here rather than in engine.py so that importing `workflow_engine` does
not pull in the part of engine.py that touches adapters. Each one is a thin
wrapper over `default_engine()`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = [
    "adapters_for_dsn",
    "database_engine",
    "export_graph",
    "export_hierarchy",
    "publish",
    "retire",
    "save_draft",
    "validate_definition",
]


def adapters_for_dsn(dsn: str, *, schema: str | None = None) -> tuple[Any, Any, Any]:
    """(definitions, store, timers) for a DSN, connected and ready.

    The three adapters always share ONE connection pool: they represent one
    database, and giving each its own pool would multiply the connections a
    process holds for no benefit.
    """
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig
    from workflow_engine.instances.postgres import SqlInstanceStore
    from workflow_engine.instances.postgres_timers import SqlTimerStore
    from workflow_engine.versioning.postgres import SqlDefinitionStore

    adapter = create_db_adapter(DBConfig.from_url(dsn, schema=schema))
    adapter.connect()
    return (
        SqlDefinitionStore(adapter),
        SqlInstanceStore(adapter),
        SqlTimerStore(adapter),
        adapter,
    )


def database_engine(dsn: str, *, schema: str | None = None, **kwargs: Any) -> Any:
    """Build an Engine on a database without going through Config.

    `Config(...)` is the documented path; this exists for callers that already
    have a DSN and want the adapters wired directly.
    """
    from workflow_engine.engine import Engine

    definitions, store, timers, _adapter = adapters_for_dsn(dsn, schema=schema)
    return Engine.build(definitions=definitions, store=store, timers=timers, **kwargs)


# ---------------------------------------------------------------------------
# API-02, module-level (over the process-wide default engine)
# ---------------------------------------------------------------------------
def validate_definition(body: Mapping[str, Any] | str, **kwargs: Any) -> list[Any]:
    """Run every single-workflow check and return ALL issues (VAL-18).

    Pure: needs no engine and no database. `kwargs` go to the validation runner
    (registry, lint level).
    """
    from workflow_engine.schema import load_definition
    from workflow_engine.validation.runner import validate_definition as _validate

    defn = load_definition(body) if isinstance(body, (str, bytes)) else body
    if not hasattr(defn, "states"):
        defn = load_definition(defn)
    return _validate(defn, **kwargs)


def save_draft(body: Mapping[str, Any], **kwargs: Any) -> Any:
    """save_draft against the default engine (API-02)."""
    from workflow_engine.engine import default_engine

    return default_engine().save_draft(body, **kwargs)


def publish(*refs: Any, **kwargs: Any) -> Any:
    """publish against the default engine (API-02)."""
    from workflow_engine.engine import default_engine

    return default_engine().publish(*refs, **kwargs)


def retire(ref: Any, **kwargs: Any) -> Any:
    """retire against the default engine (API-02)."""
    from workflow_engine.engine import default_engine

    return default_engine().retire(ref, **kwargs)


def export_graph(name: str, **kwargs: Any) -> str:
    """export_graph against the default engine (VIZ-01/02)."""
    from workflow_engine.engine import default_engine

    return default_engine().export_graph(name, **kwargs)


def export_hierarchy(name: str, **kwargs: Any) -> str:
    """export_hierarchy against the default engine (VIZ-08)."""
    from workflow_engine.engine import default_engine

    return default_engine().export_hierarchy(name, **kwargs)
