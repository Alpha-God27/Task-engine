"""VER-01 to VER-08: the definition lifecycle.

    draft --publish--> published --retire--> retired

The service holds the RULES. It never touches a database: it talks to a
DefinitionStore (an adapter) and to two things you inject:

    loader  turns a stored body into the object your engine uses (for example
            schema.load_definition). Only needed for the in-memory cache.
    gate    the publish-time check. gate(candidate_body, others) returns issues
            with a .severity of "error" or "warning". `others` maps workflow
            name -> body for every latest-published workflow plus the other
            drafts in the same publish batch (VAL-14).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from workflow_engine.versioning.diff import DefinitionDiff, diff_definitions
from workflow_engine.versioning.errors import (
    DefinitionNotFound,
    DefinitionNotPublished,
    DraftAlreadyExists,
    InvalidDefinition,
    InvalidStatusTransition,
    InvalidVersion,
    NoPublishedVersion,
    PublishBlocked,
)
from workflow_engine.versioning.model import (
    DefinitionRef,
    Status,
    StoredDefinition,
    VersionInfo,
    check_name,
    check_version,
    thaw,
)
from workflow_engine.versioning.store import DefinitionStore

Loader = Callable[[Mapping[str, Any]], Any]
Gate = Callable[[Mapping[str, Any], Mapping[str, Mapping[str, Any]]], Sequence[Any]]


@dataclass(frozen=True)
class SaveResult:
    """VAL-20: saving reports findings but never blocks."""

    stored: StoredDefinition
    issues: tuple[Any, ...]


@dataclass(frozen=True)
class PublishResult:
    published: tuple[StoredDefinition, ...]
    warnings: tuple[Any, ...]


@dataclass(frozen=True)
class Resolved:
    """A published (or retired) definition, ready to use. Treat it as read-only:
    it is shared by every caller (VER-08)."""

    ref: DefinitionRef
    body: Mapping[str, Any]
    definition: Any


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DefinitionService:
    def __init__(
        self,
        store: DefinitionStore,
        *,
        loader: Loader | None = None,
        gate: Gate | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        self._loader: Loader = loader or (lambda body: body)
        self._gate = gate
        self._clock = clock
        self._cache: dict[DefinitionRef, Resolved] = {}
        self._lock = threading.Lock()
        self.cache_hits = 0
        self.cache_misses = 0

    # ================================================================ drafts
    def save_draft(self, body: Mapping[str, Any]) -> SaveResult:
        """Create the draft for body['version'], or update it if it is still a draft.

        The version must be the next whole number (VER-03, VER-04). A published
        or retired version is never overwritten (VER-02). Returns the findings
        of the publish gate as a report, and never raises because of them."""
        name, version = self._identity(body)
        infos = self._store.list_versions(name)
        existing = next((i for i in infos if i.version == version), None)

        if existing is None:
            draft = next((i for i in infos if i.status is Status.DRAFT), None)
            if draft is not None:
                raise DraftAlreadyExists(name, draft.version)
            expected = infos[-1].version + 1 if infos else 1
            if version != expected:
                raise InvalidVersion(f"the next version of '{name}' must be {expected}, got {version}")
            stored = self._store.insert_draft(name, version, body, at=self._clock())
        else:
            stored = self._store.update_draft(existing.ref, body, at=self._clock())  # refuses non-drafts
        return SaveResult(stored, tuple(self._report(stored)))

    def new_draft(self, name: str, body: Mapping[str, Any] | None = None) -> SaveResult:
        """VER-04: a change creates version N+1 as a new draft.

        Starts from the latest version's body (whatever its status), unless a
        body is given. Fails if the workflow already has an open draft."""
        check_name(name)
        infos = self._store.list_versions(name)
        if infos and infos[-1].status is Status.DRAFT:
            raise DraftAlreadyExists(name, infos[-1].version)

        if body is None:
            if not infos:
                raise DefinitionNotFound(f"workflow '{name}'")
            base = self._store.get(infos[-1].ref)
            if base is None:
                raise DefinitionNotFound(infos[-1].ref)
            new_body = thaw(base.body)
        else:
            new_body = thaw(body)
            if new_body.get("name", name) != name:
                raise InvalidDefinition(f"body name {new_body.get('name')!r} does not match '{name}'")
        new_body["name"] = name
        new_body["version"] = infos[-1].version + 1 if infos else 1
        return self.save_draft(new_body)

    # ================================================================ publish / retire
    def publish(self, *refs: DefinitionRef) -> PublishResult:
        """Publish one draft, or several together as one batch (all or nothing).

        Errors from the gate block everything (VAL-20). A relation to a
        workflow in the same batch is allowed (VAL-14), because every batch
        member is visible to the gate."""
        if not refs:
            raise ValueError("publish needs at least one definition")
        if len({r.name for r in refs}) != len(refs):
            raise InvalidStatusTransition("a publish batch can hold only one version of each workflow")

        candidates: dict[str, StoredDefinition] = {}
        for ref in refs:
            stored = self._store.get(ref)
            if stored is None:
                raise DefinitionNotFound(ref)
            if stored.status is not Status.DRAFT:
                raise InvalidStatusTransition(f"{ref} is {stored.status.value}; only a draft can be published")
            candidates[ref.name] = stored

        warnings: list[Any] = []
        errors: list[Any] = []
        if self._gate is not None:
            pool = self._published_bodies()
            pool.update({n: s.body for n, s in candidates.items()})
            for name, stored in candidates.items():
                others = {n: b for n, b in pool.items() if n != name}
                for issue in self._gate(stored.body, others):
                    (errors if getattr(issue, "severity", None) == "error" else warnings).append(issue)
        if errors:
            raise PublishBlocked(errors, warnings)

        published = self._store.transition(list(refs), expected=Status.DRAFT, new=Status.PUBLISHED, at=self._clock())
        return PublishResult(tuple(published), tuple(warnings))

    def retire(self, ref: DefinitionRef) -> StoredDefinition:
        """VER-07: stop NEW instances on this version. Running ones continue."""
        stored = self._store.get(ref)
        if stored is None:
            raise DefinitionNotFound(ref)
        if stored.status is not Status.PUBLISHED:
            raise InvalidStatusTransition(f"{ref} is {stored.status.value}; only a published version can be retired")
        return self._store.transition([ref], expected=Status.PUBLISHED, new=Status.RETIRED, at=self._clock())[0]

    def retire_workflow(self, name: str) -> list[StoredDefinition]:
        """Retire every published version of a workflow, so no new instances can start."""
        check_name(name)
        refs = [i.ref for i in self._store.list_versions(name) if i.status is Status.PUBLISHED]
        if not refs:
            return []
        return self._store.transition(refs, expected=Status.PUBLISHED, new=Status.RETIRED, at=self._clock())

    # ================================================================ lookups
    def list_versions(self, name: str) -> list[VersionInfo]:
        return self._store.list_versions(check_name(name))

    def get(self, ref: DefinitionRef) -> Any:
        """One stored version with its body, or None. A plain read.

        Exposed so a caller (Engine.deploy, a console) can inspect a version
        without going through a private attribute or resolving it into a
        definition object.
        """
        return self._store.get(ref)

    def list_draft_revisions(self, ref: DefinitionRef) -> list[Any]:
        """PER-02: every recorded write to this version's draft, oldest first.

        Drafts are overwritten on each save; this is the audit trail of how the
        current draft came to be, kept until the version is published."""
        return self._store.list_draft_revisions(ref)

    def status_of(self, ref: DefinitionRef) -> Status:
        stored = self._store.get(ref)
        if stored is None:
            raise DefinitionNotFound(ref)
        return stored.status

    def latest_published(self, name: str) -> VersionInfo | None:
        """VER-05: the highest-numbered version that is published. Retired versions are skipped."""
        published = [i for i in self._store.list_versions(name) if i.status is Status.PUBLISHED]
        return published[-1] if published else None

    def resolve_for_new_instance(self, name: str) -> Resolved:
        """VER-05 and VER-07: new instances use the latest published version."""
        info = self.latest_published(check_name(name))
        if info is None:
            raise NoPublishedVersion(name)
        return self._resolve(info.ref)

    def resolve_for_instance(self, ref: DefinitionRef) -> Resolved:
        """VER-06: exactly the version the instance started with, forever.

        Works for published AND retired versions, so running instances carry on
        after a retire. Once loaded it is served from memory with no database
        call (VER-08)."""
        return self._resolve(ref)

    # ================================================================ VER-10
    def diff(self, name: str, old_version: int, new_version: int) -> DefinitionDiff:
        old = self._store.get(DefinitionRef(name, old_version))
        new = self._store.get(DefinitionRef(name, new_version))
        if old is None:
            raise DefinitionNotFound(DefinitionRef(name, old_version))
        if new is None:
            raise DefinitionNotFound(DefinitionRef(name, new_version))
        return diff_definitions(old.body, new.body)

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    # ================================================================ internals
    def _resolve(self, ref: DefinitionRef) -> Resolved:
        cached = self._cache.get(ref)
        if cached is not None:
            self.cache_hits += 1
            return cached
        with self._lock:
            cached = self._cache.get(ref)
            if cached is not None:
                self.cache_hits += 1
                return cached
            stored = self._store.get(ref)
            if stored is None:
                raise DefinitionNotFound(ref)
            if stored.status is Status.DRAFT:
                raise DefinitionNotPublished(ref)  # drafts change, so they are never cached
            self.cache_misses += 1
            resolved = Resolved(ref, stored.body, self._loader(stored.body))
            self._cache[ref] = resolved  # safe forever: published bodies never change (VER-02)
            return resolved

    def _report(self, stored: StoredDefinition) -> list[Any]:
        if self._gate is None:
            return []
        others = self._published_bodies(exclude=stored.name)
        return list(self._gate(stored.body, others))

    def _published_bodies(self, *, exclude: str | None = None) -> dict[str, Mapping[str, Any]]:
        """The bodies of every latest-published workflow, for the gate's `others`.

        Deliberately reads the stored BODY rather than resolving it into a
        definition object. Resolving runs the loader, and a single unloadable row
        left in the database — a body written by an older version, a hand-edited
        row — would then make *every* later publish fail, including publishing a
        workflow that has nothing to do with it. The gate already skips a sibling
        it cannot parse, so handing it raw bodies keeps one bad row contained.
        """
        out: dict[str, Mapping[str, Any]] = {}
        for name in self._store.list_names():
            if name == exclude:
                continue
            info = self.latest_published(name)
            if info is None:
                continue
            stored = self._store.get(info.ref)
            if stored is not None:
                out[name] = stored.body
        return out

    @staticmethod
    def _identity(body: Mapping[str, Any]) -> tuple[str, int]:
        if not isinstance(body, Mapping):
            raise InvalidDefinition("a definition body must be a JSON object")
        if "name" not in body or "version" not in body:
            raise InvalidDefinition("a definition needs both a 'name' and an integer 'version'")
        try:
            json.dumps(thaw(body))
        except (TypeError, ValueError) as exc:
            raise InvalidDefinition(f"body is not JSON serialisable: {exc}") from exc
        return check_name(body["name"]), check_version(body["version"])
