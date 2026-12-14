"""An in-memory TimerStore, following the same contract a database adapter must."""

from __future__ import annotations

import threading
from datetime import datetime

from workflow_engine.instances.timers import Timer, TimerStatus


class InMemoryTimerStore:
    def __init__(self) -> None:
        self._timers: dict[str, Timer] = {}
        self._lock = threading.RLock()

    def arm(self, timer: Timer) -> None:
        """TIM-02: one pending timer per (instance, state_entry, transition).

        A state may declare several timer transitions, so re-arming the SAME
        transition for the SAME visit supersedes the earlier row, while a
        DIFFERENT transition is a separate timer and coexists. This matches the
        database's partial unique index on (instance_id, state_entry, udf).

        A replaced timer is flagged CANCELLED, never removed from the dict: the
        store keeps every row the database store would keep, so a difference
        between the two adapters cannot hide here.
        """
        with self._lock:
            for existing_id, existing in list(self._timers.items()):
                if (
                    existing.arm_key == timer.arm_key
                    and existing.status is TimerStatus.PENDING
                    and existing_id != timer.id
                ):
                    self._timers[existing_id] = _replace(
                        existing,
                        status=TimerStatus.CANCELLED,
                        last_error="superseded by a re-arm of the same transition",
                    )
            self._timers[timer.id] = timer

    def cancel_for_instance(self, instance_id: str, *, state_entry: str | None = None) -> int:
        with self._lock:
            count = 0
            for timer_id, timer in list(self._timers.items()):
                if timer.instance_id != instance_id:
                    continue
                if timer.status is not TimerStatus.PENDING:
                    continue
                if state_entry is not None and timer.state_entry != state_entry:
                    continue
                self._timers[timer_id] = _replace(
                    timer, status=TimerStatus.CANCELLED
                )
                count += 1
            return count

    def get(self, timer_id: str) -> Timer | None:
        with self._lock:
            return self._timers.get(timer_id)

    def pending_for(self, instance_id: str) -> list[Timer]:
        with self._lock:
            return sorted(
                (
                    t
                    for t in self._timers.values()
                    if t.instance_id == instance_id and t.status is TimerStatus.PENDING
                ),
                key=lambda t: (t.due_at, t.id),
            )

    def claim_due(self, *, now: datetime, limit: int = 10, worker_id: str = "worker") -> list[Timer]:
        """TIM-06: claim oldest-first, and never hand the same row to two workers."""
        with self._lock:
            due = sorted(
                (
                    t
                    for t in self._timers.values()
                    if t.status is TimerStatus.PENDING and t.due_at <= now
                ),
                key=lambda t: (t.due_at, t.id),
            )[:limit]
            claimed = []
            for timer in due:
                claimed_timer = _replace(
                    timer,
                    status=TimerStatus.IN_PROGRESS,
                    attempts=timer.attempts + 1,
                    claimed_by=worker_id,
                    claimed_at=now,
                )
                self._timers[timer.id] = claimed_timer
                claimed.append(claimed_timer)
            return claimed

    def complete(self, timer_id: str, *, at: datetime) -> None:
        with self._lock:
            timer = self._timers.get(timer_id)
            if timer is None:
                return
            self._timers[timer_id] = _replace(
                timer, status=TimerStatus.COMPLETED, completed_at=at
            )

    def fail(self, timer_id: str, *, error: str, retry_at: datetime | None, at: datetime) -> None:
        """TIM-09: retry while attempts remain, otherwise mark failed."""
        with self._lock:
            timer = self._timers.get(timer_id)
            if timer is None:
                return
            if retry_at is not None and timer.can_retry:
                self._timers[timer_id] = _replace(
                    timer,
                    status=TimerStatus.PENDING,
                    due_at=retry_at,
                    last_error=error,
                    claimed_by=None,
                    claimed_at=None,
                )
            else:
                self._timers[timer_id] = _replace(
                    timer, status=TimerStatus.FAILED, last_error=error, failed_at=at
                )

    def release_stale(self, *, before: datetime, at: datetime) -> int:
        with self._lock:
            count = 0
            for timer_id, timer in list(self._timers.items()):
                if timer.status is not TimerStatus.IN_PROGRESS:
                    continue
                if timer.claimed_at is not None and timer.claimed_at < before:
                    self._timers[timer_id] = _replace(
                        timer, status=TimerStatus.PENDING, claimed_by=None, claimed_at=None
                    )
                    count += 1
            return count

    def due_count(self, *, now: datetime) -> int:
        with self._lock:
            return sum(
                1
                for t in self._timers.values()
                if t.status is TimerStatus.PENDING and t.due_at <= now
            )

    def failed(self) -> list[Timer]:
        with self._lock:
            return sorted(
                (t for t in self._timers.values() if t.status is TimerStatus.FAILED),
                key=lambda t: (t.due_at, t.id),
            )

    def all_timers(self) -> list[Timer]:
        """Test helper: every timer, whatever its status."""
        with self._lock:
            return sorted(self._timers.values(), key=lambda t: (t.due_at, t.id))

    # ---------------------------------------------------------------- OPS-02
    def metrics(self, now: datetime) -> dict[str, dict[str, int]]:
        """Timer counts by workflow: pending, overdue and failed."""
        pending: dict[str, int] = {}
        overdue: dict[str, int] = {}
        failed: dict[str, int] = {}
        with self._lock:
            for timer in self._timers.values():
                if timer.status in (TimerStatus.PENDING, TimerStatus.IN_PROGRESS):
                    pending[timer.workflow] = pending.get(timer.workflow, 0) + 1
                    if timer.status is TimerStatus.PENDING and timer.due_at <= now:
                        overdue[timer.workflow] = overdue.get(timer.workflow, 0) + 1
                elif timer.status is TimerStatus.FAILED:
                    failed[timer.workflow] = failed.get(timer.workflow, 0) + 1
        return {"pending": pending, "overdue": overdue, "failed": failed}


def _replace(timer: Timer, **changes) -> Timer:
    from dataclasses import replace

    return replace(timer, **changes)
