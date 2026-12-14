"""SQL adapter for versioning.DefinitionStore (VER-01..VER-08).

Dialect-neutral SQL shared by PostgreSQL and SQLite; the class is
`SqlDefinitionStore`, with `PostgresDefinitionStore` kept as a deprecated alias
for one minor release.

The rules live in versioning.DefinitionService. This class only stores rows and
must pass versioning.contract.StoreContract exactly as the in-memory adapter
does. The database additionally enforces VER-02 through the trigger created by
migrations/versions/0001_initial_schema.py, so even a bypassed service cannot
rewrite a published body.

Every timestamps column is stored as ISO-8601 text: the schema is shared with
SQLite, and text keeps both dialects identical without losing UTC.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from workflow_engine.db.adapter import DatabaseAdapter
from workflow_engine.db.errors import ConstraintViolationError, DatabaseError
from workflow_engine.db.time_text import parse_text, utc_text_or_none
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

_COLUMNS = "name, version, status, body, created_at, updated_at, published_at, retired_at"


# TIM-10: one canonical UTC text form, so comparisons and ordering are sound.
_iso = utc_text_or_none
_parse = parse_text


def _row_to_info(row: Mapping[str, Any]) -> VersionInfo:
    return VersionInfo(
        name=str(row["name"]),
        version=int(row["version"]),
        status=Status(str(row["status"])),
        created_at=_parse(row["created_at"]),
        updated_at=_parse(row["updated_at"]),
        published_at=_parse(row["published_at"]),
        retired_at=_parse(row["retired_at"]),
    )


def _row_to_stored(row: Mapping[str, Any]) -> StoredDefinition:
    body = row["body"]
    if isinstance(body, (str, bytes)):
        body = json.loads(body)
    return StoredDefinition(_row_to_info(row), freeze(body))


class SqlDefinitionStore:
    """A DefinitionStore backed by the workflow_definition table.

    Dialect-neutral SQL; `PostgresDefinitionStore` remains as a deprecated alias.
    """

    def __init__(self, db: DatabaseAdapter) -> None:
        self._db = db

    @property
    def db(self) -> DatabaseAdapter:
        return self._db

    # ---------------------------------------------------------------- reads
    def list_names(self) -> list[str]:
        rows = self._db.fetch_all(
            "SELECT DISTINCT name FROM workflow_definition ORDER BY name"
        )
        return [str(r["name"]) for r in rows]

    def list_versions(self, name: str) -> list[VersionInfo]:
        rows = self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM workflow_definition WHERE name = :name ORDER BY version",
            {"name": name},
        )
        return [_row_to_info(r) for r in rows]

    def get(self, ref: DefinitionRef) -> StoredDefinition | None:
        row = self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM workflow_definition "
            "WHERE name = :name AND version = :version",
            {"name": ref.name, "version": ref.version},
        )
        return _row_to_stored(row) if row else None

    # ---------------------------------------------------------------- writes
    def insert_draft(
        self, name: str, version: int, body: Mapping[str, Any], *, at: datetime
    ) -> StoredDefinition:
        check_name(name)
        check_version(version)
        check_body_matches(name, version, body)

        # The service checks this too; the adapter must not rely on that
        # (contract: "a second draft is refused before asking the database" runs
        # the other way round, so both layers hold).
        draft = self._one_draft(name)
        if draft is not None:
            raise DraftAlreadyExists(name, draft.version)

        try:
            with self._db.transaction() as tx:
                tx.execute(
                    f"INSERT INTO workflow_definition ({_COLUMNS}) VALUES "
                    "(:name, :version, :status, :body, :created_at, :updated_at, NULL, NULL)",
                    {
                        "name": name,
                        "version": version,
                        "status": Status.DRAFT.value,
                        "body": json.dumps(freeze(body) and _plain(body), sort_keys=True),
                        "created_at": _iso(at),
                        "updated_at": _iso(at),
                    },
                )
                self._record_revision(tx, name, version, body, at)
        except ConstraintViolationError as exc:
            # either the primary key (same version twice) or the one-draft index
            if "workflow_definition_one_draft" in str(exc) or "one_draft" in str(exc):
                raise DraftAlreadyExists(name, version) from exc
            raise VersionConflict(f"{name} v{version} already exists") from exc

        stored = self.get(DefinitionRef(name, version))
        if stored is None:
            raise DatabaseError(f"{name} v{version} was inserted but cannot be read back")
        return stored

    def update_draft(
        self, ref: DefinitionRef, body: Mapping[str, Any], *, at: datetime
    ) -> StoredDefinition:
        check_body_matches(ref.name, ref.version, body)
        current = self.get(ref)
        if current is None:
            raise DefinitionNotFound(ref)
        if current.status is not Status.DRAFT:
            raise DefinitionImmutable(ref, current.status)

        with self._db.transaction() as tx:
            result = tx.execute(
                "UPDATE workflow_definition SET body = :body, updated_at = :updated_at "
                "WHERE name = :name AND version = :version AND status = 'draft'",
                {
                    "body": json.dumps(_plain(body), sort_keys=True),
                    "updated_at": _iso(at),
                    "name": ref.name,
                    "version": ref.version,
                },
            )
            if result.rowcount == 0:
                # the row changed between the read and the write
                fresh = self.get(ref)
                if fresh is None:
                    raise DefinitionNotFound(ref)
                raise DefinitionImmutable(ref, fresh.status)
            self._record_revision(tx, ref.name, ref.version, body, at)

        stored = self.get(ref)
        if stored is None:
            raise DefinitionNotFound(ref)
        return stored

    def transition(
        self, refs: Sequence[DefinitionRef], *, expected: Status, new: Status, at: datetime
    ) -> list[StoredDefinition]:
        if (expected, new) not in ALLOWED_TRANSITIONS:
            raise InvalidStatusTransition(f"{expected.value} -> {new.value} is not allowed")

        stamp_col = "published_at" if new is Status.PUBLISHED else "retired_at"

        with self._db.transaction() as tx:
            # check everything first, so a failure changes nothing
            for ref in refs:
                row = tx.fetch_one(
                    "SELECT status FROM workflow_definition WHERE name = :name AND version = :version",
                    {"name": ref.name, "version": ref.version},
                )
                if row is None:
                    raise DefinitionNotFound(ref)
                actual = Status(str(row["status"]))
                if actual is not expected:
                    raise StatusConflict(ref, expected, actual)

            for ref in refs:
                result = tx.execute(
                    "UPDATE workflow_definition "
                    "SET status = :new, updated_at = :at, " + stamp_col + " = :at "
                    "WHERE name = :name AND version = :version AND status = :expected",
                    {
                        "new": new.value,
                        "expected": expected.value,
                        "at": _iso(at),
                        "name": ref.name,
                        "version": ref.version,
                    },
                )
                if result.rowcount == 0:
                    raise StatusConflict(ref, expected, expected)

        stored_list = [self.get(ref) for ref in refs]
        for ref, stored in zip(refs, stored_list):
            if stored is None:
                raise DefinitionNotFound(ref)
        return [s for s in stored_list if s is not None]

    # ---------------------------------------------------------------- helpers
    def _one_draft(self, name: str) -> VersionInfo | None:
        for info in self.list_versions(name):
            if info.status is Status.DRAFT:
                return info
        return None

    def _record_revision(self, tx: Any, name: str, version: int, body: Mapping[str, Any], at: datetime) -> None:
        """Append one revision row inside the caller's transaction.

        Numbered per (name, version). The body written is exactly what the draft
        row now holds, so the revision list reconstructs the draft's history.
        """
        row = tx.fetch_one(
            "SELECT COALESCE(MAX(revision), 0) AS n FROM workflow_definition_revision "
            "WHERE name = :name AND version = :version",
            {"name": name, "version": version},
        )
        next_revision = int(row["n"]) + 1 if row else 1
        tx.execute(
            "INSERT INTO workflow_definition_revision "
            "(name, version, revision, body, recorded_at) "
            "VALUES (:name, :version, :revision, :body, :recorded_at)",
            {
                "name": name,
                "version": version,
                "revision": next_revision,
                "body": json.dumps(_plain(body), sort_keys=True),
                "recorded_at": _iso(at),
            },
        )

    def list_draft_revisions(self, ref: DefinitionRef) -> list[DraftRevision]:
        rows = self._db.fetch_all(
            "SELECT name, version, revision, body, recorded_at "
            "FROM workflow_definition_revision "
            "WHERE name = :name AND version = :version ORDER BY revision",
            {"name": ref.name, "version": ref.version},
        )
        out: list[DraftRevision] = []
        for r in rows:
            body = r["body"]
            if isinstance(body, (str, bytes)):
                body = json.loads(body)
            out.append(
                DraftRevision(
                    name=str(r["name"]),
                    version=int(r["version"]),
                    revision=int(r["revision"]),
                    body=freeze(body),
                    at=_parse(r["recorded_at"]),
                )
            )
        return out


def _plain(value: Any) -> Any:
    """A JSON-serialisable copy: read-only mappings and tuples become dicts/lists."""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def __getattr__(name: str):
    """T-12: the old dialect-specific name is a deprecated alias."""
    if name == "PostgresDefinitionStore":
        import warnings

        warnings.warn(
            "PostgresDefinitionStore is deprecated; use SqlDefinitionStore",
            DeprecationWarning, stacklevel=2,
        )
        return SqlDefinitionStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
