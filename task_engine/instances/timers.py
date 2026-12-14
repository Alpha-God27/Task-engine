"""TIM-05: the durable timer table, as a port.

A timer is armed when an instance enters a state that has a timer transition
(TIM-02), and cancelled when it leaves that state (TIM-02). It is stored, never
held in memory (TIM-05), so a restart or a second worker loses nothing.

+-------------+--------------------------------------------------------------+
| field       | meaning                                                      |
+-------------+--------------------------------------------------------------+
| id          | identity of this timer                                       |
| instance_id | who is waiting                                               |
| workflow    | denormalised for reporting                                   |
| version     | the pinned definition version                                |
| from_state  | the state that armed it                                      |
| state_entry | TIM-07 staleness token: the entry that armed it              |
| due_at      | TIM-01 / TIM-10: when it should fire, always UTC             |
| status      | pending / in_progress / completed / cancelled / failed        |
| attempts    | TIM-09: how many times it has been tried                     |
| max_attempts| TIM-09: when to give up                                      |
| last_error  | TIM-09: why the last attempt failed                          |
+-------------+--------------------------------------------------------------+
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Protocol, runtime_checkable


class TimerStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class Timer:
    """TIM-05: one durable timer row."""

    id: str
    instance_id: str
    workflow: str
    workflow_version: int
    from_state: str
    state_entry: str
    due_at: datetime
    status: TimerStatus = TimerStatus.PENDING
    attempts: int = 0
    max_attempts: int = 3
    last_error: str | None = None
    claimed_by: str | None = None
    claimed_at: datetime | None = None
    completed_at: datetime | None = None
    failed_at: datetime | None = None
    udf: str | None = None
    targets: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_due(self) -> bool:
        return self.status is TimerStatus.PENDING

    @property
    def can_retry(self) -> bool:
        return self.attempts < self.max_attempts

    @property
    def arm_key(self) -> tuple[str, str, str]:
        """TIM-02: what makes two timer rows "the same timer".

        A state may declare several timer transitions (remind in 2 days,
        auto-reject in 7). Each is its own timer, so the identity of a timer is
        (state entry, the transition that armed it) — not just the state entry.
        Re-arming the SAME transition for the SAME visit is idempotent; arming a
        DIFFERENT transition must be allowed to coexist.

        `udf` is the transition's identity here: it is required on every
        transition and is what the timer will run, so two transitions from one
        state differ by it (or by their targets, which is folded in as a
        fallback for the unusual case of one UDF declared twice with different
        durations).
        """
        return (self.instance_id, self.state_entry, self.udf or "")


@runtime_checkable
class TimerStore(Protocol):
    """TIM-05 / TIM-06: what the scheduler needs from storage."""

    def arm(self, timer: Timer) -> None:
        """TIM-02: record a timer. A second arm for the same instance and state
        entry replaces the first, so re-entering a state does not double-fire."""
        ...

    def cancel_for_instance(self, instance_id: str, *, state_entry: str | None = None) -> int:
        """TIM-02: cancel pending timers when the instance leaves a state.

        state_entry limits it to the entry that armed them, so a stale timer
        from an earlier visit is not cancelled by accident.
        """
        ...

    def get(self, timer_id: str) -> Timer | None: ...

    def pending_for(self, instance_id: str) -> list[Timer]: ...

    def claim_due(
        self, *, now: datetime, limit: int = 10, worker_id: str = "worker"
    ) -> list[Timer]:
        """TIM-06 / TIM-12: claim up to `limit` due timers, oldest first.

        SKIP LOCKED semantics: a second worker never receives a row already
        claimed by the first.
        """
        ...

    def complete(self, timer_id: str, *, at: datetime) -> None: ...

    def fail(
        self, timer_id: str, *, error: str, retry_at: datetime | None, at: datetime
    ) -> None:
        """TIM-09: re-arm for a retry, or mark failed when attempts are exhausted."""
        ...

    def release_stale(self, *, before: datetime, at: datetime) -> int:
        """TIM-09: re-arm timers claimed by a worker that died."""
        ...

    def due_count(self, *, now: datetime) -> int:
        """OPS-04: scheduler lag uses this."""
        ...

    def failed(self) -> list[Timer]:
        """OPS-05: the failed timer report."""
        ...
