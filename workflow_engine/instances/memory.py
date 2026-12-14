"""An in-memory adapter for tests and demos.

It follows the same contract a database adapter must follow, including
all-or-nothing transitions (a snapshot is restored on rollback) and optimistic
concurrency (update_state refuses if the instance moved under you).
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from workflow_engine.instances.errors import (
    ConcurrencyConflict,
    DuplicateInstance,
    InstanceNotFound,
    InvalidInstance,
    ParentNotFound,
)
from workflow_engine.instances.model import HistoryEntry, Instance, freeze
from workflow_engine.instances.store import EffectRecord, FailedAttempt, InstanceFilter, Page


class InMemoryInstanceStore:
    def __init__(self) -> None:
        self._instances: dict[str, Instance] = {}
        self._history: dict[str, list[HistoryEntry]] = {}
        self._children: dict[str, list[str]] = {}  # parent id -> child ids, in creation order
        self._effects: list[EffectRecord] = []
        self.failed_attempts: list[FailedAttempt] = []
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- writes
    def insert_instance(self, instance: Instance, *, history: HistoryEntry) -> None:
        with self._lock:
            if instance.id in self._instances:
                raise DuplicateInstance(instance.id)
            if instance.parent_id is not None and instance.parent_id not in self._instances:
                raise ParentNotFound(instance.parent_id)  # nothing has been written yet
            self._instances[instance.id] = instance
            self._history[instance.id] = [history]
            if instance.parent_id is not None:
                self._children.setdefault(instance.parent_id, []).append(instance.id)

    def append_history(self, entry: HistoryEntry) -> None:
        with self._lock:
            if entry.instance_id not in self._instances:
                raise InstanceNotFound(entry.instance_id)
            self._history[entry.instance_id].append(entry)

    def redact_history_ctx(self, *, older_than: datetime, limit: int | None = None) -> int:
        """PER-07: same rule as the SQL adapter, applied to the in-memory lists.

        A redacted entry keeps every audit column; only ctx is emptied and the
        marker is set. A new frozen HistoryEntry replaces the old one, so any
        reader holding the previous value still sees the original.
        """
        from dataclasses import replace

        with self._lock:
            redacted = 0
            for instance_id, rows in self._history.items():
                for i, entry in enumerate(rows):
                    if redacted and limit is not None and redacted >= limit:
                        break
                    if entry.redacted or entry.at >= older_than:
                        continue
                    rows[i] = replace(entry, ctx=freeze({}), redacted=True)
                    redacted += 1
                if limit is not None and redacted >= limit:
                    break
            return redacted

    def record_failed_attempt(self, attempt: FailedAttempt) -> None:
        """PER-03: kept outside the transaction, so a rollback cannot erase it."""
        with self._lock:
            self.failed_attempts.append(attempt)

    def list_failed_attempts(self, *, run_id: str | None = None) -> list[FailedAttempt]:
        """SEC-06: failures across instances, optionally one run only."""
        with self._lock:
            rows = list(self.failed_attempts)
        if run_id is not None:
            rows = [a for a in rows if a.run_id == run_id]
        return rows

    # ---------------------------------------------------------------- TRN-05
    @contextmanager
    def transaction(self) -> Iterator["InMemoryTransaction"]:
        """Snapshot, hand out a transactional view, then commit or restore.

        A real adapter gets this from the database. Here the snapshot is a deep
        copy, which is why rollback has the same all-or-nothing guarantee.
        """
        with self._lock:
            snapshot = (
                dict(self._instances),
                {k: list(v) for k, v in self._history.items()},
                {k: list(v) for k, v in self._children.items()},
                list(self._effects),
            )
            tx = InMemoryTransaction(self)
            try:
                yield tx
            except BaseException:
                self._instances, self._history, self._children, self._effects = (
                    snapshot[0].copy(),
                    {k: list(v) for k, v in snapshot[1].items()},
                    {k: list(v) for k, v in snapshot[2].items()},
                    list(snapshot[3]),
                )
                raise

    # ---------------------------------------------------------------- reads
    def get_instance(self, instance_id: str) -> Instance | None:
        with self._lock:
            return self._instances.get(instance_id)

    def get_history(self, instance_id: str) -> list[HistoryEntry]:
        with self._lock:
            return list(self._history.get(instance_id, []))

    def list_history(
        self, *, run_id: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[HistoryEntry]:
        """SEC-06: history rows across instances, optionally one run only."""
        with self._lock:
            rows = [
                entry
                for entries in self._history.values()
                for entry in entries
                if run_id is None or entry.run_id == run_id
            ]
        rows.sort(key=lambda e: (e.at, e.instance_id))
        window = rows[offset:] if limit is None else rows[offset : offset + limit]
        return list(window)

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        with self._lock:
            kids = [self._instances[cid] for cid in self._children.get(instance_id, [])]
        if relation is not None:
            kids = [k for k in kids if k.relation == relation]
        return kids

    def list_instances(
        self, flt: InstanceFilter, *, limit: int | None = None, offset: int = 0
    ) -> Page:
        with self._lock:
            matches = [i for i in self._instances.values() if _matches(i, flt)]
        matches.sort(key=lambda i: (i.created_at, i.id))
        total = len(matches)
        window = matches[offset:] if limit is None else matches[offset : offset + limit]
        return Page(items=tuple(window), total=total, limit=limit, offset=offset)

    def get_instances(self, ids: Sequence[str]) -> list[Instance]:
        with self._lock:
            return [self._instances[i] for i in ids if i in self._instances]

    def find_by_idempotency_key(self, instance_id: str, key: str) -> HistoryEntry | None:
        """TRN-04: a plain read, so no transaction scope is needed."""
        with self._lock:
            for entry in self._history.get(instance_id, []):
                if entry.idempotency_key == key:
                    return entry
            return None

    # ---------------------------------------------------------------- UDF-10
    @property
    def effects(self) -> list[EffectRecord]:
        """Effects written by committed transactions, in commit order."""
        with self._lock:
            return list(self._effects)

    # ---------------------------------------------------------------- OPS-02
    def metrics(self, now: datetime) -> dict[str, Any]:
        """Read-only aggregates for `engine.metrics()`."""
        from workflow_engine.instances.metrics import bucket_for, empty_buckets

        with self._lock:
            instances = list(self._instances.values())
            failures = list(self.failed_attempts)

        counts: dict[str, dict[str, int]] = {}
        time_in: dict[str, dict[str, dict[str, Any]]] = {}
        for inst in instances:
            counts.setdefault(inst.workflow, {})
            counts[inst.workflow][inst.state] = counts[inst.workflow].get(inst.state, 0) + 1
            if inst.completed:
                continue
            age = max(0.0, (now - inst.state_entered_at).total_seconds())
            entry = time_in.setdefault(inst.workflow, {}).setdefault(
                inst.state, {"oldest_seconds": age, "buckets": empty_buckets()}
            )
            entry["oldest_seconds"] = max(entry["oldest_seconds"], age)
            entry["buckets"][bucket_for(age)] += 1

        failed: dict[str, dict[str, int]] = {}
        for attempt in failures:
            failed.setdefault(attempt.workflow, {})
            key = attempt.udf or ""
            failed[attempt.workflow][key] = failed[attempt.workflow].get(key, 0) + 1

        return {
            "instances_by_workflow_and_state": counts,
            "time_in_state": time_in,
            "failed_attempts": failed,
        }


class InMemoryTransaction:
    """A transactional view over an InMemoryInstanceStore."""

    def __init__(self, store: InMemoryInstanceStore) -> None:
        self._store = store

    def get_instance(self, instance_id: str) -> Instance | None:
        return self._store.get_instance(instance_id)

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        return self._store.get_children(instance_id, relation)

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
        with self._store._lock:
            current = self._store._instances.get(instance_id)
            if current is None:
                raise InstanceNotFound(instance_id)
            if current.state != expected_state:
                raise ConcurrencyConflict(instance_id, expected_state, current.state)
            moved = Instance(
                id=current.id,
                workflow=current.workflow,
                workflow_version=current.workflow_version,
                state=new_state,
                ctx=freeze(ctx),
                parent_id=current.parent_id,
                relation=current.relation,
                state_entered_at=at,
                created_at=current.created_at,
                updated_at=at,
                # SEC-06: the run never changes over an instance's life
                run_id=current.run_id,
                # TIM-07: every entry into a state gets a new sequence number
                entry_seq=current.entry_seq + 1,
                # PER-02: flag, never delete
                completed=completed or current.completed,
                completed_at=(at if completed else current.completed_at),
                completion_reason=(
                    completion_reason if completed else current.completion_reason
                ),
            )
            self._store._instances[instance_id] = moved
            return moved

    def append_history(self, entry: HistoryEntry) -> None:
        self._store.append_history(entry)

    def replace_instance(self, instance: Instance) -> None:
        """PAR-11: metadata-only rewrite. A state change must use update_state."""
        with self._store._lock:
            current = self._store._instances.get(instance.id)
            if current is None:
                raise InstanceNotFound(instance.id)
            if instance.state != current.state:
                raise InvalidInstance(
                    "replace_instance cannot change the state; use update_state so the "
                    "change is guarded and recorded in history"
                )
            self._store._instances[instance.id] = instance

    def record_effects(self, effects: Sequence[EffectRecord]) -> None:
        with self._store._lock:
            self._store._effects.extend(effects)

    def find_by_idempotency_key(self, instance_id: str, key: str) -> HistoryEntry | None:
        with self._store._lock:
            for entry in self._store._history.get(instance_id, []):
                if entry.idempotency_key == key:
                    return entry
            return None


def _matches(inst: Instance, flt: InstanceFilter) -> bool:
    """INS-06: every set field is an AND."""
    if flt.workflow is not None and inst.workflow != flt.workflow:
        return False
    if flt.version is not None and inst.workflow_version != flt.version:
        return False
    if flt.state is not None and inst.state != flt.state:
        return False
    if flt.parent_id is not None and inst.parent_id != flt.parent_id:
        return False
    if flt.relation is not None and inst.relation != flt.relation:
        return False
    if flt.states and inst.state not in flt.states:
        return False
    if flt.run_id is not None and inst.run_id != flt.run_id:
        return False
    return True
