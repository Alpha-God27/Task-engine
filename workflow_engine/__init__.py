"""workflow-engine: a validated, UDF-driven workflow engine.

The public surface is deliberately small. A host application needs:

    from workflow_engine import Engine, Config, register_udf

    engine = Engine(Config(dsn=os.environ["DATABASE_URL"], schema="workflow"))
    engine.load_definitions("workflows/")
    engine.create_instance("DocumentApproval", ctx={"doc": "x"})

Everything else — stores, schedulers, adapters — is reachable through the
subpackages, but the names re-exported here are the supported ones and the only
ones covered by the compatibility promise.

Importing this module has NO side effects: it does not read the environment,
open a connection, or create a table. Wiring happens in `Engine(...)`, and the
schema is created by `workflow-engine migrate`, never behind your back.
"""

from __future__ import annotations

# ------------------------------------------------------------------ the core
from workflow_engine.api import (
    export_graph,
    export_hierarchy,
    publish,
    retire,
    save_draft,
    validate_definition,
)
from workflow_engine.config import Config
from workflow_engine.engine import (
    Engine,
    Stuck,
    available_actions,
    create_instance,
    default_engine,
    find_stuck,
    fire,
    get_children,
    get_history,
    get_instance,
    run_scheduler_forever,
    run_scheduler_once,
    set_default_engine,
)
from workflow_engine.udf.registry import UdfRegistry, default_registry, register_udf
from workflow_engine.udf.callbacks import (
    CallbackRegistry,
    default_callbacks,
    register_callback,
)

# --------------------------------------------------------------- the errors
# API-04 asks for typed errors by category. They already exist per package; this
# is the one place a host application should import them from, so a rename inside
# a package cannot break caller code.
from workflow_engine.db.errors import (
    ConfigError,
    DatabaseError,
    DriverNotInstalledError,
    SchemaVersionError,
)
from workflow_engine.instances.errors import (
    ConcurrencyConflict,
    InstanceError,
    InstanceNotFound,
    InvalidContext,
    InvalidInstance,
    NotAuthorized,
    ParentHasLiveChildren,
    ParentNotActive,
    ParentNotFound,
    TerminalInstanceState,
    TransitionError,
    TransitionNotAllowed,
)
from workflow_engine.udf.errors import (
    MissingUdfError,
    TransitionRejected,
    UdfContractError,
    UdfError,
)
from workflow_engine.validation.issues import Issue
from workflow_engine.versioning.errors import (
    DefinitionImmutable,
    DefinitionNotFound,
    PublishBlocked,
    VersioningError,
)


def __getattr__(name: str):
    """Lazily resolve the optional parts, so importing the core stays cheap.

    A host that only validates definitions should not pay for a database driver
    at import time. `Config` and the error classes are cheap (no driver, no
    SQLAlchemy) and stay eager; everything reached here may pull one in.
    """
    if name in ("migrate", "schema_version", "check_schema_version",
                "latest_revision", "current", "reset"):
        from workflow_engine.db import migrations

        return getattr(migrations, name)
    if name == "PostgresDatabaseAdapter":
        from workflow_engine.db.postgres import PostgresDatabaseAdapter

        return PostgresDatabaseAdapter
    if name == "SqliteDatabaseAdapter":
        from workflow_engine.db.sqlite import SqliteDatabaseAdapter

        return SqliteDatabaseAdapter
    raise AttributeError(f"module 'workflow_engine' has no attribute {name!r}")


__version__ = "0.3.0"
#: The schema revision this release expects. `Engine` refuses to run against a
#: database that is older, and `workflow-engine migrate` is how you catch up.
SCHEMA_VERSION = "0008"

__all__ = [
    # construction
    "Config",
    "Engine",
    # the module-level API (API-02)
    "available_actions",
    "create_instance",
    "default_engine",
    "export_graph",
    "export_hierarchy",
    "find_stuck",
    "fire",
    "get_children",
    "get_history",
    "get_instance",
    "publish",
    "retire",
    "run_scheduler_forever",
    "run_scheduler_once",
    "save_draft",
    "set_default_engine",
    "validate_definition",
    # UDFs
    "UdfRegistry",
    "default_registry",
    "register_udf",
    # callbacks
    "CallbackRegistry",
    "default_callbacks",
    "register_callback",
    # errors
    "ConcurrencyConflict",
    "ConfigError",
    "DatabaseError",
    "DefinitionImmutable",
    "DefinitionNotFound",
    "DriverNotInstalledError",
    "InstanceError",
    "InstanceNotFound",
    "InvalidContext",
    "InvalidInstance",
    "Issue",
    "MissingUdfError",
    "NotAuthorized",
    "ParentHasLiveChildren",
    "ParentNotActive",
    "ParentNotFound",
    "PublishBlocked",
    "Stuck",
    "TerminalInstanceState",
    "TransitionError",
    "TransitionNotAllowed",
    "TransitionRejected",
    "UdfContractError",
    "UdfError",
    "VersioningError",
    # metadata
    "SCHEMA_VERSION",
    "SchemaVersionError",
    "__version__",
]
