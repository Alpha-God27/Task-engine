"""Factory functions for creating database and worker adapters (Adapter Pattern)."""

from __future__ import annotations

from workflow_engine.db.adapter import DatabaseAdapter
from workflow_engine.db.config import DBConfig
from workflow_engine.db.postgres import PostgresDatabaseAdapter
from workflow_engine.db.sqlite import SqliteDatabaseAdapter
from workflow_engine.db.worker_adapter import WorkerDBAdapter


def create_db_adapter(url_or_config: str | DBConfig | None = None) -> DatabaseAdapter:
    """Create and return a DatabaseAdapter instance based on URL or DBConfig.

    Examples:
        adapter = create_db_adapter("sqlite:///:memory:")
        adapter = create_db_adapter("postgresql://user:pass@localhost:5432/my_engine")
        adapter = create_db_adapter(DBConfig(driver="postgres", database="prod"))
    """
    if url_or_config is None:
        config = DBConfig(driver="sqlite", database=":memory:")
    elif isinstance(url_or_config, str):
        config = DBConfig.from_url(url_or_config)
    elif isinstance(url_or_config, DBConfig):
        config = url_or_config
    else:
        raise TypeError(f"Expected str, DBConfig, or None, got {type(url_or_config).__name__}")

    if config.driver == "postgres":
        return PostgresDatabaseAdapter(config)
    if config.driver == "sqlite":
        return SqliteDatabaseAdapter(config)

    raise ValueError(f"Unknown database driver: '{config.driver}'")


def create_worker_adapter(
    db_adapter: DatabaseAdapter, worker_id: str | None = None
) -> WorkerDBAdapter:
    """Wrap a DatabaseAdapter with worker-specific operations (Adapter Pattern).

    The returned WorkerDBAdapter gives scheduler and transition workers
    row-level lock handling (SKIP LOCKED), out-of-transaction failure logging,
    and heartbeat management.
    """
    return WorkerDBAdapter(db_adapter, worker_id=worker_id)
