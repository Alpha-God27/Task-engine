"""The vocabulary of definition versioning: statuses, references, stored records."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Any

from workflow_engine.versioning.errors import InvalidDefinition, InvalidVersion

NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


class Status(str, Enum):
    """VER-01"""

    DRAFT = "draft"
    PUBLISHED = "published"
    RETIRED = "retired"


# The only moves a definition can ever make. There is no way back.
ALLOWED_TRANSITIONS = frozenset({
    (Status.DRAFT, Status.PUBLISHED),
    (Status.PUBLISHED, Status.RETIRED),
})


def check_version(value: object) -> int:
    """VER-03: a version is a whole number of 1 or more. True, 2.0 and "2" are not."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidVersion(f"version must be an integer of 1 or more, got {value!r}")
    return value


def check_name(value: object) -> str:
    if not isinstance(value, str) or not NAME_PATTERN.fullmatch(value):
        raise InvalidDefinition(
            f"workflow name must start with a letter and use only letters, digits, '_' or '-', got {value!r}")
    return value


@dataclass(frozen=True)
class DefinitionRef:
    """Points at exactly one version of one workflow. An instance stores one of
    these for its whole life (VER-06)."""

    name: str
    version: int

    def __post_init__(self) -> None:
        check_name(self.name)
        check_version(self.version)

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"


@dataclass(frozen=True)
class VersionInfo:
    """Everything about a version except its body. Cheap to list."""

    name: str
    version: int
    status: Status
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None = None
    retired_at: datetime | None = None

    @property
    def ref(self) -> DefinitionRef:
        return DefinitionRef(self.name, self.version)


@dataclass(frozen=True)
class StoredDefinition:
    info: VersionInfo
    body: Mapping[str, Any]

    @property
    def ref(self) -> DefinitionRef:
        return self.info.ref

    @property
    def name(self) -> str:
        return self.info.name

    @property
    def version(self) -> int:
        return self.info.version

    @property
    def status(self) -> Status:
        return self.info.status


@dataclass(frozen=True)
class DraftRevision:
    """One recorded write to a draft, kept so draft edits leave a trace.

    versioning stores only the CURRENT body of a draft, so successive edits to a
    draft overwrite each other with no record of what was there before. A
    revision row captures each write (creation and every update), so the history
    of a draft is recoverable until it is published and becomes immutable.
    """

    name: str
    version: int
    revision: int
    body: Mapping[str, Any]
    at: datetime


def check_body_matches(name: str, version: int, body: Mapping[str, Any]) -> None:
    """Adapters call this before writing: the body must say the same name and
    version as the row that holds it."""
    if not isinstance(body, Mapping):
        raise InvalidDefinition("a definition body must be a JSON object")
    if body.get("name") != name:
        raise InvalidDefinition(f"body name {body.get('name')!r} does not match {name!r}")
    if body.get("version") != version or isinstance(body.get("version"), bool):
        raise InvalidDefinition(f"body version {body.get('version')!r} does not match {version!r}")
    try:
        json.dumps(thaw(body))
    except (TypeError, ValueError) as exc:
        raise InvalidDefinition(f"body is not JSON serialisable: {exc}") from exc


def freeze(value: Any) -> Any:
    """Read-only deep copy: dicts become read-only mappings and lists become tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    return value


def thaw(value: Any) -> Any:
    """Editable deep copy of anything freeze() produced (or any JSON-like value)."""
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value
