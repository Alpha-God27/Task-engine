"""TIM-01 to TIM-13: time-based transitions.

TIM-01  a timer transition's `after` is counted from entry into the source state
TIM-02  armed on entry (including a self loop), cancelled on exit
TIM-03  runs as actor "system"
TIM-04  escalation: a UDF may return the same state, which re-arms
TIM-05  durable timers, in a TimerStore, never in memory
TIM-06  several workers, safely (SKIP LOCKED in a real adapter)
TIM-07  staleness guard: fire only if the instance is still in the entry that armed it
TIM-08  at-least-once, with an idempotency key so a repeat is harmless
TIM-09  retries with backoff, then failed
TIM-10  all times UTC
TIM-11  injectable clock
TIM-12  overdue timers fire in due order
TIM-13  run_scheduler_once / run_scheduler_forever

The state entry token is what makes TIM-07 possible: `state_entered_at` is
different for every entry into a state (it is reset on every move, including a
self loop), so a timer armed by an earlier visit can recognise that it is stale.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from workflow_engine.instances.durations import parse_duration
from workflow_engine.instances.timers import Timer, TimerStatus, TimerStore


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# reading timer transitions out of a definition
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class TimerTransition:
    """TIM-01: one timer transition, with its duration already parsed."""

    from_states: tuple[str, ...]
    targets: tuple[str, ...]
    udf: str
    after: str
    duration: timedelta

    def applies_to(self, state: str) -> bool:
        return state in self.from_states


def timer_transitions(defn: Any) -> list[TimerTransition]:
    out: list[TimerTransition] = []
    for move in getattr(defn, "transitions", ()):
        if getattr(move, "trigger", None) != "timer":
            continue
        after = getattr(move, "after", None)
        if not after:
            continue
        out.append(
            TimerTransition(
                from_states=tuple(move.from_states),
                targets=tuple(move.targets),
                udf=move.udf,
                after=after,
                duration=parse_duration(after),
            )
        )
    return out


def timers_for_state(defn: Any, state: str) -> list[TimerTransition]:
    return [t for t in timer_transitions(defn) if t.applies_to(state)]


def state_entry_token(instance: Any) -> str:
    """TIM-07: the token identifying one visit to the current state.

    It combines the monotonic `entry_seq` with the entry time. The counter is what
    makes it unambiguous: `state_entered_at` alone is a bare timestamp, and two
    visits within one microsecond — a fast self loop, or any move under an
    injected/frozen clock — produce the SAME instant, so the guard could not tell
    an old timer from a new one. The timestamp is kept in the token so it stays
    readable in a report and still differs across a restart where the sequence
    restarts from a stored value.

    Every entry into a state increments `entry_seq`, so `A -> B -> A` gives the
    two visits different tokens even when the clock has not moved.
    """
    seq = getattr(instance, "entry_seq", 0)
    return f"{seq}@{instance.state_entered_at.isoformat()}"


# --------------------------------------------------------------------------
# TIM-02: arming and cancelling
# --------------------------------------------------------------------------
def arm_timers(
    store: TimerStore,
    *,
    instance: Any,
    definition_for: Callable[[Any], Any],
    now: datetime,
    id_factory: Callable[[], str] | None = None,
) -> list[Timer]:
    """TIM-02: arm every timer transition leaving the instance's current state.

    Called on entry, including after a self loop, because the token has changed.
    """
    defn = definition_for(instance)
    entry = state_entry_token(instance)
    new_id = id_factory or (lambda: uuid.uuid4().hex)
    armed = []
    for move in timers_for_state(defn, instance.state):
        timer = Timer(
            id=new_id(),
            instance_id=instance.id,
            workflow=instance.workflow,
            workflow_version=instance.workflow_version,
            from_state=instance.state,
            state_entry=entry,
            due_at=now + move.duration,   # TIM-01: from entry into the state
            status=TimerStatus.PENDING,
            udf=move.udf,
            targets=move.targets,
        )
        store.arm(timer)
        armed.append(timer)
    return armed


def cancel_timers(
    store: TimerStore,
    *,
    instance_id: str,
    state_entry: str | None = None,
) -> int:
    """TIM-02: cancel on exit. Passing the old entry avoids cancelling a new one."""
    return store.cancel_for_instance(instance_id, state_entry=state_entry)


def rearm_after_transition(
    store: TimerStore,
    *,
    before: Any,
    after: Any,
    definition_for: Callable[[Any], Any],
    now: datetime,
    id_factory: Callable[[], str] | None = None,
) -> tuple[int, list[Timer]]:
    """TIM-02/TIM-04: cancel what the old state armed, then arm the new state.

    This also covers a self loop: `after` has a new token, so the old timer is
    cancelled and a fresh one is armed for the same state.
    """
    cancelled = cancel_timers(store, instance_id=before.id, state_entry=state_entry_token(before))
    armed = arm_timers(
        store, instance=after, definition_for=definition_for, now=now, id_factory=id_factory
    )
    return cancelled, armed


# --------------------------------------------------------------------------
# TIM-07: is a claimed timer still meaningful?
# --------------------------------------------------------------------------
def is_stale(timer: Timer, instance: Any) -> bool:
    """TIM-07: the timer belongs to an entry the instance has already left."""
    return state_entry_token(instance) != timer.state_entry or instance.state != timer.from_state


# --------------------------------------------------------------------------
# TIM-09: backoff
# --------------------------------------------------------------------------
def backoff_delay(attempts: int, *, base: timedelta = timedelta(seconds=30)) -> timedelta:
    """TIM-09: exponential backoff. attempts=1 -> base, 2 -> 2x, 3 -> 4x, capped.

    The cap is applied to the *exponent* rather than to the result, so a large
    attempt count cannot overflow computing 2**n.
    """
    exponent = min(max(0, attempts - 1), 6)   # 6 doublings = 64x, the cap
    return base * (2 ** exponent)
