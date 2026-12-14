"""The port: everything the instance service needs from a database.

The service never touches a database. A PostgreSQL adapter (or any other)
implements this Protocol, and instances.contract.InstanceStoreContract is the
test suite that proves an adapter behaves correctly.

Only what sections 5 and 6 need is here. Timer writes arrive with section 8, so
an adapter grows a method at a time.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from workflow_engine.instances.model import HistoryEntry, Instance


@dataclass(frozen=True)
class EffectRecord:
    """UDF-10: one external side effect, written in the same transaction as the
    transition and delivered only after it commits."""

    kind: str
    payload: Mapping[str, Any]
    key: str


@dataclass(frozen=True)
class FailedAttempt:
    """TRN-06 / PER-03: a transition that failed, stored OUTSIDE the rolled-back
    transaction so the audit trail survives."""

    instance_id: str
    workflow: str
    workflow_version: int
    from_state: str
    action: str | None
    udf: str | None
    actor: str
    error: str
    at: datetime
    idempotency_key: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    #: SEC-06: the run whose transition failed, so a failure report is scoped too
    run_id: str | None = None


@dataclass(frozen=True)
class InstanceFilter:
    """INS-06: which instances to list. Every field is an AND; None means 'any'.

    There is no `terminal` field: a store does not know which states are end
    states. The service resolves that into `states` before asking the store.
    """

    workflow: str | None = None
    version: int | None = None
    state: str | None = None
    parent_id: str | None = None
    relation: str | None = None
    states: Sequence[str] = field(default_factory=tuple)
    #: SEC-06: scope the listing to one run (or tenant, or batch). This is the
    #: field that makes two executions of the same workflow separate piles rather
    #: than one pile ordered by time.
    run_id: str | None = None


@dataclass(frozen=True)
class Page:
    """INS-06: one page of results plus enough to ask for the next one."""

    items: tuple[Instance, ...]
    total: int
    limit: int | None
    offset: int

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total


@runtime_checkable
class InstanceTransaction(Protocol):
    """TRN-05: one unit of work. Everything written through this object either
    commits together or rolls back together.

    The service uses it so the UDF run, the state change, the history row and
    the effects cannot be split apart by a crash.
    """

    def get_instance(self, instance_id: str) -> Instance | None: ...

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        """PAR-05 / PAR-09: a parent's children, read inside the same transaction."""
        ...

    def update_state(
        self,
        instance_id: str,
        *,
        expected_state: str,
        new_state: str,
        ctx: Mapping[str, Any],
        at: datetime,
        completed: bool = False,
        completion_reason: str | None = None,
    ) -> Instance:
        """Move the instance, but only if it is still in `expected_state`.

        PER-02: when the new state is an end state the caller sets `completed`,
        which flags the row as finished. Nothing is ever deleted, so this flag is
        how "done" is recorded.

        ConcurrencyConflict  someone else moved it first; nothing changed
        InstanceNotFound     no such instance
        """
        ...

    def append_history(self, entry: HistoryEntry) -> None: ...

    def replace_instance(self, instance: Instance) -> None:
        """PAR-11: rewrite an instance's non-state fields (ctx, relation, parent).

        State must not change here: a state change goes through update_state so
        it is guarded by the expected-state check and always writes history.
        """
        ...

    def record_effects(self, effects: Sequence[EffectRecord]) -> None:
        """UDF-10: store effects in this same transaction. Delivery happens after commit."""
        ...

    def find_by_idempotency_key(self, instance_id: str, key: str) -> HistoryEntry | None:
        """TRN-04: the earlier result of a replayed call, or None."""
        ...


@runtime_checkable
class InstanceStore(Protocol):
    # ---------------------------------------------------------------- writes
    def insert_instance(self, instance: Instance, *, history: HistoryEntry) -> None:
        """Store a new instance and its creation history row, in one transaction.

        DuplicateInstance     that id already exists
        ParentNotFound        its parent_id does not refer to a stored instance
        """
        ...

    def append_history(self, entry: HistoryEntry) -> None:
        """PER-02: append one row. History is never updated or deleted."""
        ...

    def redact_history_ctx(self, *, older_than: datetime, limit: int | None = None) -> int:
        """PER-07: age out ctx snapshots older than `older_than`.

        Clears ONLY the ctx payload and sets ctx_redacted/ctx_redacted_at. The
        row, its from/to/action/trigger/udf/actor/timestamp and inputs survive,
        because they are the audit trail. Returns how many rows were redacted.

        This is the single, deliberate exception to append-only: it is an UPDATE,
        but a redaction is not a rewrite — it removes the payload, never the
        record. Adapters must refuse to touch any other column.
        """
        ...

    def record_failed_attempt(self, attempt: FailedAttempt) -> None:
        """TRN-06 / PER-03: store a failed attempt outside any rolled-back transaction."""
        ...

    @property
    def failed_attempts(self) -> list[FailedAttempt]:
        """Every recorded failure, in the order recorded. Used by reports and tests."""
        ...

    def list_failed_attempts(self, *, run_id: str | None = None) -> list[FailedAttempt]:
        """SEC-06: failures across instances, optionally scoped to one run.

        The failure report a run-page shows: "what broke in this run", without
        filtering the global list by hand.
        """
        ...

    @property
    def effects(self) -> list[EffectRecord]:
        """UDF-10: effects written by COMMITTED transactions, in commit order.

        Delivery to the outside world happens after the commit; that is the
        outbox the spec asks for.
        """
        ...

    def transaction(self) -> AbstractContextManager[InstanceTransaction]:
        """TRN-05: a transactional scope that commits on normal exit and rolls
        back on exception."""
        ...

    # ---------------------------------------------------------------- reads
    def get_instance(self, instance_id: str) -> Instance | None:
        """One instance, or None. The returned ctx must not alias stored data."""
        ...

    def get_history(self, instance_id: str) -> list[HistoryEntry]:
        """INS-05: every history row for an instance, oldest first. [] if unknown."""
        ...

    def list_history(
        self, *, run_id: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[HistoryEntry]:
        """SEC-06: history rows across many instances, optionally one run only.

        This is the read a report uses: "what happened in run X" without first
        collecting every instance id in that run. Ordered oldest first.
        """
        ...

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        """INS-05: instances whose parent is this one, optionally one relation only."""
        ...

    def list_instances(self, flt: InstanceFilter, *, limit: int | None = None, offset: int = 0) -> Page:
        """INS-06: filter, then paginate. Order is stable (created_at, then id)."""
        ...

    def get_instances(self, ids: Sequence[str]) -> list[Instance]:
        """Fetch several instances by id, in the order given. Missing ids are skipped."""
        ...

    def find_by_idempotency_key(self, instance_id: str, key: str) -> HistoryEntry | None:
        """TRN-04: the earlier result recorded under this key, or None.

        A plain read. Scoped per instance, because a key identifies one attempt
        of one instance.
        """
        ...
