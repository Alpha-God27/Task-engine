"""An in-memory adapter for tests and demos. It follows the same contract a
database adapter must follow, including all-or-nothing transitions."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from workflow_engine.versioning.errors import (
    DefinitionImmutable,
    DefinitionNotFound,
    DraftAlreadyExists,
    InvalidStatusTransition,
    StatusConflict,
    VersionConflict,
)
from workflow_engine.versioning.model import (
    ALLOWED_TRANSITIONS,
    DefinitionRef,
    DraftRevision,
    Status,
    StoredDefinition,
    VersionInfo,
    check_body_matches,
    check_name,
    check_version,
    freeze,
)


class InMemoryDefinitionStore:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, int], dict[str, Any]] = {}
        #: PER-02-style audit: every write to a draft, keyed by (name, version).
        self._revisions: dict[tuple[str, int], list[DraftRevision]] = {}
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- reads
    def list_names(self) -> list[str]:
        with self._lock:
            return sorted({name for name, _ in self._rows})

    def list_versions(self, name: str) -> list[VersionInfo]:
        with self._lock:
            return [self._info(row) for (n, _), row in sorted(self._rows.items()) if n == name]

    def get(self, ref: DefinitionRef) -> StoredDefinition | None:
        with self._lock:
            row = self._rows.get((ref.name, ref.version))
            return self._stored(row) if row else None

    # ---------------------------------------------------------------- writes
    def insert_draft(self, name: str, version: int, body: Mapping[str, Any], *, at: datetime) -> StoredDefinition:
        check_name(name)
        check_version(version)
        check_body_matches(name, version, body)
        with self._lock:
            if (name, version) in self._rows:
                raise VersionConflict(f"{name} v{version} already exists")
            for (n, v), row in self._rows.items():
                if n == name and row["status"] is Status.DRAFT:
                    raise DraftAlreadyExists(name, v)
            row = {"name": name, "version": version, "status": Status.DRAFT, "body": freeze(body),
                   "created_at": at, "updated_at": at, "published_at": None, "retired_at": None}
            self._rows[(name, version)] = row
            self._record_revision(name, version, body, at)
            return self._stored(row)

    def update_draft(self, ref: DefinitionRef, body: Mapping[str, Any], *, at: datetime) -> StoredDefinition:
        check_body_matches(ref.name, ref.version, body)
        with self._lock:
            row = self._rows.get((ref.name, ref.version))
            if row is None:
                raise DefinitionNotFound(ref)
            if row["status"] is not Status.DRAFT:
                raise DefinitionImmutable(ref, row["status"])
            row["body"] = freeze(body)
            row["updated_at"] = at
            self._record_revision(ref.name, ref.version, body, at)
            return self._stored(row)

    def list_draft_revisions(self, ref: DefinitionRef) -> list[DraftRevision]:
        with self._lock:
            return list(self._revisions.get((ref.name, ref.version), []))

    def _record_revision(self, name: str, version: int, body: Mapping[str, Any], at: datetime) -> None:
        revisions = self._revisions.setdefault((name, version), [])
        revisions.append(
            DraftRevision(name=name, version=version, revision=len(revisions) + 1,
                          body=freeze(body), at=at)
        )

    def transition(self, refs: Sequence[DefinitionRef], *, expected: Status, new: Status, at: datetime) -> list[StoredDefinition]:
        if (expected, new) not in ALLOWED_TRANSITIONS:
            raise InvalidStatusTransition(f"{expected.value} -> {new.value} is not allowed")
        with self._lock:
            rows = []
            for ref in refs:  # check everything first, so a failure changes nothing
                row = self._rows.get((ref.name, ref.version))
                if row is None:
                    raise DefinitionNotFound(ref)
                if row["status"] is not expected:
                    raise StatusConflict(ref, expected, row["status"])
                rows.append(row)
            for row in rows:
                row["status"] = new
                row["updated_at"] = at
                if new is Status.PUBLISHED:
                    row["published_at"] = at
                else:
                    row["retired_at"] = at
            return [self._stored(row) for row in rows]

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _info(row: dict[str, Any]) -> VersionInfo:
        return VersionInfo(row["name"], row["version"], row["status"], row["created_at"],
                           row["updated_at"], row["published_at"], row["retired_at"])

    def _stored(self, row: dict[str, Any]) -> StoredDefinition:
        return StoredDefinition(self._info(row), row["body"])  # body is already read-only
