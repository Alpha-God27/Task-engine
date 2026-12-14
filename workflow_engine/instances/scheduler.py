"""TIM-03 to TIM-13: the scheduler.

    run_scheduler_once()   claim what is due, fire it, return a report
    run_scheduler_forever() loop until stopped

A timer fires like a transition: the UDF runs, the state moves, history is
written, new timers are armed — all in one transaction (TRN-05's guarantee,
reused here). Because it fires "as the engine", the actor is "system" (TIM-03)
and the idempotency key is derived from the timer (TIM-08), so an at-least-once
delivery cannot apply the same transition twice.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from workflow_engine.instances.errors import ConcurrencyConflict, TerminalInstanceState
from workflow_engine.instances.model import HistoryEntry, freeze, thaw
from workflow_engine.instances.parents import ParentFiring, ParentOutcome, fire_parent_transitions
from workflow_engine.instances.store import EffectRecord
from workflow_engine.instances.timer_rules import (
    backoff_delay,
    is_stale,
    rearm_after_transition,
)
from workflow_engine.instances.timers import Timer, TimerStore
from workflow_engine.udf.errors import TransitionRejected
from workflow_engine.udf.executor import execute_udf
from workflow_engine.udf.callbacks import CallbackError
from workflow_engine.udf.handle import UdfCall
from workflow_engine.udf.registry import UdfRegistry

log = logging.getLogger("workflow_engine.scheduler")

ACTOR = "system"  # TIM-03


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class TimerFiring:
    """What happened to one claimed timer."""

    timer_id: str
    instance_id: str
    outcome: str          # fired | stale | rejected | failed
    from_state: str | None = None
    to_state: str | None = None
    error: str | None = None
    #: SEC-06: the run the instance belongs to, so the fire log can carry it.
    run_id: str | None = None
    #: PAR-05: parent child-event transitions that ran because of this timer move.
    parent_firings: tuple[ParentFiring, ...] = ()


@dataclass(frozen=True)
class SchedulerReport:
    """TIM-13: what one run did. Cheap to log, easy to test."""

    claimed: int = 0
    fired: int = 0
    stale: int = 0
    rejected: int = 0
    failed: int = 0
    released_stale: int = 0
    firings: tuple[TimerFiring, ...] = field(default_factory=tuple)

    @property
    def total_handled(self) -> int:
        return self.fired + self.stale + self.rejected + self.failed


class Scheduler:
    """TIM-13: claim-and-fire, one run at a time."""

    def __init__(
        self,
        store: Any,                    # InstanceStore
        timers: TimerStore,
        instances: Any,                # InstanceService
        registry: UdfRegistry,
        *,
        clock: Callable[[], datetime] = _utc_now,
        backend: Any = None,
        worker_id: str = "scheduler",
        max_attempts: int = 3,
        stale_after: timedelta = timedelta(minutes=5),
        timers_factory: Any = None,
        callbacks: Any = None,
        masker: Any = None,
    ) -> None:
        self._store = store
        self._timers = timers
        self._instances = instances
        self._registry = registry
        #: Callback registry, shared with the transition service so a timer move
        #: runs the same on_enter/on_exit hooks a manual move does.
        self._callbacks = callbacks
        #: SEC-05: applied to the history snapshot a timer writes.
        self._masker = masker
        # TIM-11: honour an explicit clock; otherwise use UTC now. Falling
        # through to None made run_once() crash on a NoneType call.
        self._clock = clock if clock is not None else _utc_now
        self._backend = backend
        self._worker_id = worker_id
        self._max_attempts = max_attempts
        self._stale_after = stale_after
        self._stop = threading.Event()

    # ================================================================ TIM-13
    def run_once(self, *, limit: int = 10) -> SchedulerReport:
        """TIM-13: one claim-and-fire pass. Safe to run from many processes."""
        now = self._clock()
        released = self._timers.release_stale(
            before=now - self._stale_after, at=now
        )
        # TIM-12: claim_due returns oldest-due first
        claimed = self._timers.claim_due(now=now, limit=limit, worker_id=self._worker_id)

        firings = [self._fire(timer) for timer in claimed]
        return SchedulerReport(
            claimed=len(claimed),
            fired=sum(1 for f in firings if f.outcome == "fired"),
            stale=sum(1 for f in firings if f.outcome == "stale"),
            rejected=sum(1 for f in firings if f.outcome == "rejected"),
            failed=sum(1 for f in firings if f.outcome == "failed"),
            released_stale=released,
            firings=tuple(firings),
        )

    def run_forever(
        self,
        *,
        interval_seconds: float = 1.0,
        limit: int = 10,
        on_report: Callable[[SchedulerReport], None] | None = None,
    ) -> None:
        """TIM-13: loop until stop() is called. Intended for a worker process.

        `_stop` is the shutdown signal: it starts CLEARED, and stop() sets it.
        (It used to be a single `_running` event that run_forever SET and stop()
        also SET, so `while _running.is_set()` was true from the start and the
        `wait()` used for the sleep returned immediately — the loop ran exactly
        one pass and exited, and stop() could never stop it.)
        """
        self._stop.clear()
        while not self._stop.is_set():
            report = self.run_once(limit=limit)
            if on_report is not None:
                on_report(report)
            elif report.total_handled:
                log.info(
                    "scheduler: claimed=%d fired=%d stale=%d rejected=%d failed=%d",
                    report.claimed, report.fired, report.stale,
                    report.rejected, report.failed,
                )
            # TIM-11: sleeping is the caller's clock in tests; here it is real time
            if self._stop.wait(interval_seconds):
                break

    def stop(self) -> None:
        """Ask run_forever to exit after the pass in progress."""
        self._stop.set()

    # ================================================================ one timer
    def _fire(self, timer: Timer) -> TimerFiring:
        """OPS-03: run one timer and write exactly one structured record."""
        import time

        from workflow_engine.observability import emit

        started = time.perf_counter()
        result, error_code = "failed", None
        from_state = to_state = run_id = None
        try:
            firing = self._fire_timer(timer)
            if firing.outcome == "fired":
                result = "ok"
            elif firing.outcome in ("stale", "rejected"):
                result = "rejected"
            else:
                result = "failed"
            from_state, to_state, run_id = firing.from_state, firing.to_state, firing.run_id
            if firing.error:
                error_code = firing.error.split(":", 1)[0].strip()
            return firing
        except BaseException as exc:
            error_code = type(exc).__name__
            raise
        finally:
            emit(
                instance_id=timer.instance_id,
                workflow=timer.workflow,
                workflow_version=timer.workflow_version,
                action=None,
                trigger="timer",
                actor=ACTOR,
                from_state=from_state,
                to_state=to_state,
                udf=timer.udf,
                duration_ms=(time.perf_counter() - started) * 1000,
                result=result,
                error_code=error_code,
                run_id=run_id,
            )

    def _fire_timer(self, timer: Timer) -> TimerFiring:
        now = self._clock()

        # TIM-07: the staleness guard, checked before any work
        instance = self._store.get_instance(timer.instance_id)
        if instance is None or is_stale(timer, instance):
            self._timers.complete(timer.id, at=now)   # nothing to do; close it out
            return TimerFiring(
                timer_id=timer.id, instance_id=timer.instance_id, outcome="stale",
                run_id=instance.run_id if instance is not None else None,
            )

        defn = self._instances.definition_for(instance)
        call = UdfCall(
            instance_id=instance.id,
            workflow=instance.workflow,
            workflow_version=instance.workflow_version,
            from_state=instance.state,
            state_entry=timer.state_entry,     # TIM-08: stable across retries of THIS timer
            udf_name=timer.udf or "",
            targets=timer.targets,
            actor=ACTOR,                       # TIM-03
            roles=frozenset(),
            relations=frozenset(getattr(defn, "relations", {}) or {}),
        )

        try:
            with self._store.transaction() as tx:
                # re-read inside the transaction: another worker may have moved it
                current = tx.get_instance(timer.instance_id)
                if current is None or is_stale(timer, current):
                    self._timers.complete(timer.id, at=now)
                    return TimerFiring(
                        timer_id=timer.id, instance_id=timer.instance_id, outcome="stale",
                        run_id=current.run_id,
                    )

                # Callbacks run here too. A timer is just another way to move, and
                # a definition that declares on_enter/on_exit must behave the same
                # whether a human or the clock caused the move — otherwise the
                # hooks are silently skipped for exactly the transitions nobody is
                # watching.
                from workflow_engine.udf.callbacks import run_callbacks
                from workflow_engine.udf.handle import EngineHandle

                handle = EngineHandle(call, self._backend)
                if self._callbacks is not None:
                    run_callbacks(
                        self._callbacks, self._state_callbacks(defn, current.state, "on_exit"),
                        cb_ctx := thaw(current.ctx), handle,
                        where=f"state '{current.state}' on_exit",
                    )
                else:
                    cb_ctx = thaw(current.ctx)

                outcome = execute_udf(self._registry, call, cb_ctx, self._backend)
                if self._callbacks is not None:
                    final_ctx = thaw(outcome.ctx)
                    run_callbacks(
                        self._callbacks,
                        self._state_callbacks(defn, outcome.target, "on_enter"),
                        final_ctx, handle,
                        where=f"state '{outcome.target}' on_enter",
                    )
                else:
                    final_ctx = thaw(outcome.ctx)
                fired_at = self._clock()

                moved = tx.update_state(
                    current.id,
                    expected_state=current.state,
                    new_state=outcome.target,
                    ctx=final_ctx,
                    at=fired_at,
                    # PER-02: a timer that lands in an end state finishes the
                    # instance by flagging it.
                    completed=outcome.target in {
                        s.name for s in defn.states if s.is_end_state
                    },
                    completion_reason=(
                        f"timer '{timer.udf}' fired into '{outcome.target}'"
                        if outcome.target in {s.name for s in defn.states if s.is_end_state}
                        else None
                    ),
                )
                tx.append_history(
                    HistoryEntry(
                        instance_id=current.id,
                        from_state=current.state,
                        to_state=outcome.target,
                        trigger="timer",
                        actor=ACTOR,
                        ctx=self._masker(final_ctx) if self._masker is not None else freeze(final_ctx),
                        at=fired_at,
                        udf=timer.udf,
                        idempotency_key=self._timer_key(timer),   # TIM-08
                        # PER-02: record the trigger's own parameters too, so the
                        # row explains which targets were allowed.
                        inputs={"timer_id": timer.id, "targets": list(timer.targets or ())},
                        # SEC-06: the row belongs to the same run as its instance
                        run_id=current.run_id,
                    )
                )
                self._timers.complete(timer.id, at=fired_at)
                # TIM-02: leaving the state cancels what it armed; TIM-04: entering
                # the new state (even the same one) arms afresh
                rearm_after_transition(
                    self._timers,
                    before=current,
                    after=moved,
                    definition_for=self._instances.definition_for,
                    now=fired_at,
                )
                # PAR-05: a timer move is a state change like any other, so the
                # parent's child-event transitions must fire here too, in this
                # same transaction. Without this a child that times out (for
                # example an interview no-show) never notifies its parent.
                parent_firings = fire_parent_transitions(
                    tx,
                    child=moved,
                    definition_for=self._instances.definition_for,
                    run_udf=self._run_parent_udf,
                    actor=ACTOR,
                    now=fired_at,
                    rearm=self._rearm_parent,
                    masker=self._masker,
                )
        except TransitionRejected as exc:
            return self._retry(timer, exc, now)
        except (ConcurrencyConflict, TerminalInstanceState) as exc:
            # the instance moved underneath us: the next run will see it is stale
            self._timers.complete(timer.id, at=now)
            return TimerFiring(
                timer_id=timer.id, instance_id=timer.instance_id,
                outcome="stale", error=f"{type(exc).__name__}: {exc}",
            )
        except CallbackError as exc:
            # A missing callback is a DEFINITION bug, not a transient failure:
            # retrying will fail identically forever. Fail the timer and say why.
            return self._retry(timer, exc, now)
        except Exception as exc:          # noqa: BLE001 - a callback raised
            # A callback that raises is treated like a failing UDF: the move rolled
            # back, so retry with backoff and then mark the timer failed. Letting
            # it escape would kill the worker loop over one bad definition.
            return self._retry(timer, exc, now)

        return TimerFiring(
            timer_id=timer.id,
            instance_id=timer.instance_id,
            outcome="fired",
            from_state=current.state,
            to_state=moved.state,
            run_id=current.run_id,
            parent_firings=tuple(parent_firings),
        )

    def _run_parent_udf(self, move: Any, parent: Any, ctx: dict[str, Any]) -> ParentOutcome:
        """PAR-05: run a parent's child-event UDF under the normal UDF contract."""
        defn = self._instances.definition_for(parent)
        call = UdfCall(
            instance_id=parent.id,
            workflow=parent.workflow,
            workflow_version=parent.workflow_version,
            from_state=parent.state,
            state_entry=parent.state_entered_at.isoformat(),
            udf_name=move.udf,
            targets=tuple(move.targets),
            actor=ACTOR,
            roles=frozenset(),
            relations=frozenset(getattr(defn, "relations", {}) or {}),
        )
        outcome = execute_udf(self._registry, call, ctx, self._backend)
        effects = tuple(
            EffectRecord(kind=e.kind, payload=freeze(e.payload), key=e.key)
            for e in outcome.effects
        )
        return ParentOutcome(target=outcome.target, ctx=outcome.ctx, effects=effects)

    def _state_callbacks(self, defn: Any, state_name: str, kind: str) -> list[str]:
        """`on_enter` / `on_exit` for a state, by name (mirrors TransitionService)."""
        for state in getattr(defn, "states", ()):
            if state.name == state_name:
                return list(getattr(state, kind, ()) or ())
        return []

    def _rearm_parent(self, before: Any, after: Any, now: Any) -> None:
        """TIM-02: a parent moved by a child event re-arms its timers too."""
        rearm_after_transition(
            self._timers,
            before=before,
            after=after,
            definition_for=self._instances.definition_for,
            now=now,
        )

    # ================================================================ TIM-09
    def _retry(self, timer: Timer, exc: BaseException, now: datetime) -> TimerFiring:
        error = f"{type(exc).__name__}: {exc}"
        # TIM-09: the scheduler's configured ceiling is honoured even when the
        # timer row was armed with the default. Take the stricter of the two.
        limit = min(timer.max_attempts or self._max_attempts, self._max_attempts)
        exhausted = timer.attempts >= limit
        self._timers.fail(
            timer.id,
            error=error,
            retry_at=None if exhausted else now + backoff_delay(timer.attempts),
            at=now,
        )
        return TimerFiring(
            timer_id=timer.id,
            instance_id=timer.instance_id,
            outcome="failed" if exhausted else "rejected",
            error=error,
        )

    @staticmethod
    def _timer_key(timer: Timer) -> str:
        """TIM-08: derived from the timer, so a repeated delivery is a no-op."""
        return f"timer:{timer.id}:{timer.state_entry}"
