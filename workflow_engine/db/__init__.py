"""Database connection and worker adapters (Adapter Pattern).

Decouples the workflow application engine and background workers from concrete
database technologies.

The concrete adapters are imported LAZILY via `__getattr__`: importing this
package must not require psycopg. A host that installs only the core (no
`[postgres]` extra) can still import the engine, the schema and the in-memory
stores; touching a PostgreSQL name then raises a clear ImportError instead of
failing everything at import time.
"""

from __future__ import annotations

from workflow_engine.db.adapter import DatabaseAdapter, QueryResult, Transaction
from workflow_engine.db.config import DBConfig
from workflow_engine.db.errors import (
    ConnectionFailedError,
    ConstraintViolationError,
    DatabaseError,
    DriverNotInstalledError,
    LockAcquisitionError,
    RecordNotFoundError,
    TransactionError,
)
from workflow_engine.db.worker_adapter import (
    DueTimer,
    WorkerDatabasePort,
    WorkerDBAdapter,
)

_LAZY = {
    "PostgresDatabaseAdapter": "workflow_engine.db.postgres",
    "SqliteDatabaseAdapter": "workflow_engine.db.sqlite",
    "create_db_adapter": "workflow_engine.db.factory",
    "create_worker_adapter": "workflow_engine.db.factory",
}


def __getattr__(name: str):
    module_path = _LAZY.get(name)
    if module_path is None:
        raise AttributeError(f"module 'workflow_engine.db' has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(module_path), name)

__all__ = [
    # Ports and Interfaces
    "DatabaseAdapter",
    "Transaction",
    "QueryResult",
    "WorkerDatabasePort",
    "DueTimer",
    # Concrete Adapters
    "PostgresDatabaseAdapter",
    "SqliteDatabaseAdapter",
    "WorkerDBAdapter",
    # Config and Factory
    "DBConfig",
    "create_db_adapter",
    "create_worker_adapter",
    # Errors
    "DatabaseError",
    "ConnectionFailedError",
    "TransactionError",
    "LockAcquisitionError",
    "RecordNotFoundError",
    "ConstraintViolationError",
    "DriverNotInstalledError",
]
