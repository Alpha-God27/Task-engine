"""Definition lifecycle and versioning (tasks.md section 4)."""

from workflow_engine.versioning.diff import DefinitionDiff, FieldChange, ItemChange, diff_definitions
from workflow_engine.versioning.errors import (
    DefinitionImmutable, DefinitionNotFound, DefinitionNotPublished, DraftAlreadyExists,
    InvalidDefinition, InvalidStatusTransition, InvalidVersion, NoPublishedVersion,
    PublishBlocked, StatusConflict, VersioningError, VersionConflict,
)
from workflow_engine.versioning.memory import InMemoryDefinitionStore
from workflow_engine.versioning.model import (
    ALLOWED_TRANSITIONS, DefinitionRef, Status, StoredDefinition, VersionInfo,
    check_body_matches, freeze, thaw,
)
from workflow_engine.versioning.postgres import SqlDefinitionStore
from workflow_engine.versioning.service import DefinitionService, PublishResult, Resolved, SaveResult
from workflow_engine.versioning.store import DefinitionStore

__all__ = [name for name in dir() if not name.startswith("_")]


def __getattr__(name: str):
    """T-12: keep the old dialect-specific name working for one minor release."""
    if name == "PostgresDefinitionStore":
        import warnings

        warnings.warn(
            "PostgresDefinitionStore is deprecated; use SqlDefinitionStore",
            DeprecationWarning, stacklevel=2,
        )
        return SqlDefinitionStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
