"""Typed errors for definition lifecycle and versioning (API-04)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


class VersioningError(Exception):
    """Base class for everything the versioning package raises."""


# ---- validation
class InvalidVersion(VersioningError):
    """VER-03: versions are integers, 1 or more (and the next version must be N+1)."""


class InvalidDefinition(VersioningError):
    """The body is not usable: no name, no version, not JSON, or it disagrees with its key."""


class PublishBlocked(VersioningError):
    """VAL-20: publishing is blocked because the publish gate found errors."""

    def __init__(self, errors: Sequence[Any], warnings: Sequence[Any] = ()):
        lines = [f"  - {getattr(e, 'code', '')} {getattr(e, 'path', '')}: {getattr(e, 'message', e)}"
                 for e in errors]
        super().__init__(f"publish blocked by {len(errors)} error(s):\n" + "\n".join(lines))
        self.errors = list(errors)
        self.warnings = list(warnings)


# ---- not found
class DefinitionNotFound(VersioningError):
    def __init__(self, what: object):
        super().__init__(f"definition {what} was not found")
        self.what = what


class NoPublishedVersion(VersioningError):
    """New instances need a published version, and there is none (VER-05, VER-07)."""

    def __init__(self, name: str):
        super().__init__(f"workflow '{name}' has no published version, so no new instances can start")
        self.name = name


class DefinitionNotPublished(VersioningError):
    """An instance can only be pinned to a published (or later retired) version."""

    def __init__(self, ref: object):
        super().__init__(f"definition {ref} is still a draft and cannot be used by instances")
        self.ref = ref


# ---- lifecycle rules
class DefinitionImmutable(VersioningError):
    """VER-02: published and retired definitions cannot be changed or deleted."""

    def __init__(self, ref: object, status: object):
        super().__init__(f"definition {ref} is {getattr(status, 'value', status)} and cannot be changed; "
                         "create the next version as a new draft instead")
        self.ref = ref
        self.status = status


class InvalidStatusTransition(VersioningError):
    """Only draft -> published and published -> retired are allowed (VER-01)."""


# ---- concurrency
class VersionConflict(VersioningError):
    """That (name, version) already exists, usually because someone else created it first."""


class DraftAlreadyExists(VersionConflict):
    """A workflow has at most one open draft. Edit it with save_draft instead."""

    def __init__(self, name: str, version: int):
        super().__init__(f"workflow '{name}' already has an open draft (version {version}); "
                         "edit that draft instead of creating another")
        self.name = name
        self.version = version


class StatusConflict(VersioningError):
    """The definition was not in the expected status, usually because someone else changed it first."""

    def __init__(self, ref: object, expected: object, actual: object):
        super().__init__(f"definition {ref} is {getattr(actual, 'value', actual)}, "
                         f"expected {getattr(expected, 'value', expected)}")
        self.ref = ref
        self.expected = expected
        self.actual = actual
