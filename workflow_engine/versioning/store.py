"""The port: everything the versioning service needs from a database.

The service never touches a database. A PostgreSQL adapter (or any other)
implements this Protocol, and versioning.contract.StoreContract is the test
suite that proves an adapter behaves correctly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

from workflow_engine.versioning.model import DefinitionRef, DraftRevision, Status, StoredDefinition, VersionInfo


class DefinitionStore(Protocol):
    def list_names(self) -> list[str]:
        """Every workflow name that has at least one version, sorted."""
        ...

    def list_versions(self, name: str) -> list[VersionInfo]:
        """All versions of a workflow, oldest first, WITHOUT bodies. [] if unknown."""
        ...

    def get(self, ref: DefinitionRef) -> StoredDefinition | None:
        """One version with its body, or None. The returned body must not alias
        the store's data: changing it must never change what is stored."""
        ...

    def insert_draft(self, name: str, version: int, body: Mapping[str, Any], *, at: datetime) -> StoredDefinition:
        """Create a new draft.
        VersionConflict      that (name, version) already exists
        DraftAlreadyExists   the workflow already has an open draft (a VersionConflict)
        InvalidDefinition    body name/version disagree with the arguments
        """
        ...

    def update_draft(self, ref: DefinitionRef, body: Mapping[str, Any], *, at: datetime) -> StoredDefinition:
        """Replace a DRAFT's body.
        DefinitionNotFound   no such version
        DefinitionImmutable  it is published or retired (VER-02)
        InvalidDefinition    body name/version disagree with ref
        """
        ...

    def list_draft_revisions(self, ref: DefinitionRef) -> list[DraftRevision]:
        """Every recorded write to this (draft) version, oldest first.

        A draft's body is overwritten on each save, so without this list the
        successive edits would leave no trace. Returns [] for a version that has
        no revisions (e.g. a version created before revision tracking).
        """
        ...

    def transition(
        self, refs: Sequence[DefinitionRef], *, expected: Status, new: Status, at: datetime
    ) -> list[StoredDefinition]:
        """Move every ref from `expected` to `new`, ALL OR NOTHING, in one transaction.
        Sets published_at (to published) or retired_at (to retired) and updated_at to `at`.
        The body is never touched.
        InvalidStatusTransition  (expected, new) is not draft->published or published->retired
        DefinitionNotFound       a ref does not exist (nothing changes)
        StatusConflict           a ref is not currently in `expected` (nothing changes)
        Returns the updated records in the order of `refs`.
        """
        ...
