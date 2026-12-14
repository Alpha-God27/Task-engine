"""TRN-01 to TRN-07: manual transitions.

    result = fire("inst-1", "approve", actor="alice", roles={"reviewer"})

The rules live here; storage is an InstanceStore adapter. One call does all of
this inside a single transaction (TRN-05):

    1. check the instance is not terminal          (INS-04)
    2. find the manual transition for the action   (TRN-01)
    3. check the actor's roles                     (TRN-02)
    4. replay a previous call with the same key    (TRN-04)
    5. run the UDF on a private ctx copy           (UDF-02/03/04)
    6. move the instance, append history, store effects

If the UDF raises, the transaction rolls back and a failed attempt is written
separately (TRN-06), so the audit trail survives the rollback.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from workflow_engine.instances.errors import (
    ConcurrencyConflict,
    NotAuthorized,
    ParentHasLiveChildren,
    TerminalInstanceState,
    TransitionNotAllowed,
    TransitionError,
)
from workflow_engine.instances.children import EngineBackend
from workflow_engine.instances.model import HistoryEntry, Instance, freeze, thaw
from workflow_engine.instances.parents import ParentOutcome, fire_parent_transitions
from workflow_engine.instances.roles import is_allowed, normalize_roles
from workflow_engine.instances.service import InstanceService
from workflow_engine.instances.store import EffectRecord, FailedAttempt, InstanceStore
from workflow_engine.instances.timer_rules import rearm_after_transition
from workflow_engine.udf.errors import TransitionRejected
from workflow_engine.udf.executor import execute_udf
from workflow_engine.udf.handle import Aggregate, ChildRef, EngineHandle, HandleBackend, UdfCall
from workflow_engine.udf.registry import UdfRegistry


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Transition:
    """One manual transition of a definition, as the engine sees it."""

    from_states: tuple[str, ...]
    targets: tuple[str, ...]
    udf: str
    action: str
    allowed_roles: tuple[str, ...]
    #: Callbacks around the move (transitions-style hooks), in declaration order.
    before: tuple[str, ...] = ()
    after_callbacks: tuple[str, ...] = ()
    #: Record the event without changing state: no enter/exit, no timer re-arm.
    internal: bool = False

    def applies_to(self, state: str) -> bool:
        return state in self.from_states


@dataclass(frozen=True)
class FireResult:
    """What one fire() call produced."""

    instance: Instance
    from_state: str
    to_state: str
    action: str
    udf: str
    actor: str
    replayed: bool = False
    effects: tuple[EffectRecord, ...] = ()
    history: HistoryEntry | None = None
    #: PAR-05: parent child-event transitions that ran in the same transaction.
    parent_firings: tuple[Any, ...] = ()


@dataclass(frozen=True)
class AvailableAction:
    """TRN-03: one action the caller may take right now."""

    action: str
    targets: tuple[str, ...]
    roles: tuple[str, ...]


class _ChildOpsUnavailable(HandleBackend):
    """Section 6 needs no child operations; section 7 replaces this backend.

    UDFs that call create_child/children/fire_child/aggregate in a workflow with
    no section-7 wiring get a clear error instead of a silent empty result.
    """

    def create_child(self, parent_id: str, relation: str, ctx: dict[str, Any], start_state: str | None) -> ChildRef:
        raise TransitionError("create_child is not available yet (see tasks.md section 7)")

    def children(self, parent_id: str, relation: str) -> list[ChildRef]:
        raise TransitionError("children is not available yet (see tasks.md section 7)")

    def fire_child(self, parent_id: str, child_id: str, action: str, actor: str, roles: frozenset[str]) -> ChildRef:
        raise TransitionError("fire_child is not available yet (see tasks.md section 7)")

    def cancel_children(
        self, parent_id: str, relation: str, action: str, actor: str, roles: frozenset[str]
    ) -> list[ChildRef]:
        raise TransitionError("cancel_children is not available yet (see tasks.md section 7)")

    def aggregate(self, parent_id: str, relation: str) -> Aggregate:
        raise TransitionError("aggregate is not available yet (see tasks.md section 7)")


# --------------------------------------------------------------------------
# reading transitions out of a definition
# --------------------------------------------------------------------------
def manual_transitions(defn: Any) -> list[Transition]:
    """Every manual transition of a definition, ignoring timer and child-event ones."""
    out: list[Transition] = []
    for move in getattr(defn, "transitions", ()):
        if getattr(move, "trigger", None) != "manual":
            continue
        action = getattr(move, "action", None)
        if not action:
            continue
        out.append(
            Transition(
                from_states=tuple(move.from_states),
                targets=tuple(move.targets),
                udf=move.udf,
                action=action,
                allowed_roles=tuple(getattr(move, "allowed_roles", ()) or ()),
                before=tuple(getattr(move, "before", ()) or ()),
                after_callbacks=tuple(getattr(move, "after_callbacks", ()) or ()),
                internal=bool(getattr(move, "internal", False)),
            )
        )
    return out


def transition_for(defn: Any, state: str, action: str) -> Transition | None:
    """TRN-01: the one manual transition leaving `state` with this action."""
    for move in manual_transitions(defn):
        if move.applies_to(state) and move.action == action:
            return move
    return None


def actions_from(defn: Any, state: str) -> list[Transition]:
    return [m for m in manual_transitions(defn) if m.applies_to(state)]


class TransitionService:
    def __init__(
        self,
        store: InstanceStore,
        instances: InstanceService,
        registry: UdfRegistry,
        *,
        clock: Callable[[], datetime] = _utc_now,
        backend: HandleBackend | None = None,
        timers: Any = None,
        callbacks: Any = None,
        masker: Any = None,
    ) -> None:
        self._store = store
        self._instances = instances
        self._registry = registry
        #: SEC-05: applied to history snapshots and failed-attempt details.
        self._masker = masker
        #: CallbackRegistry for before/after/on_enter/on_exit. Optional: a caller
        #: with no callbacks anywhere never has to supply one.
        self._callbacks = callbacks
        # TIM-11: an explicit clock is honoured; None falls back to UTC now.
        self._clock = clock if clock is not None else _utc_now
        # PAR-02/PAR-10: without an explicit backend, UDFs get the real one, so
        # engine.create_child and engine.aggregate work with no extra wiring.
        self._backend = backend or EngineBackend(
            store, instances, self._fire_for_child
        )
        # TIM-02: with a timer store, a transition cancels what the old state
        # armed and arms whatever the new state needs, inside the same commit.
        self._timers = timers

    def _snapshot(self, ctx: Any) -> Any:
        """The value stored in history: masked, then frozen as before."""
        return self._masker(ctx) if self._masker is not None else freeze(ctx)

    def _fire_for_child(
        self, child_id: str, action: str, actor: str, roles: frozenset[str]
    ) -> FireResult:
        """PAR-10: the backend calls back into fire() so a child is acted on with
        exactly the same rules as a top-level call."""
        return self.fire(child_id, action, actor=actor, roles=roles)

    def use_backend(self, backend: HandleBackend) -> None:
        """Replace the handle backend.

        The engine builds one backend and shares it between this service and the
        scheduler, so a UDF gets the same handle whether it runs from a manual
        fire or a timer.
        """
        self._backend = backend

    # ================================================================ TRN-03
    def available_actions(
        self, instance: Instance | str, roles: str | Any = None
    ) -> list[AvailableAction]:
        """TRN-03: actions this caller may take, without running any UDF.

        The roles are the caller's (SEC-01). Terminal instances and actions
        whose roles do not intersect are left out.
        """
        inst = self._resolve(instance)
        held = normalize_roles(roles)
        defn = self._definition(inst)
        if inst.state in self._end_states(defn):
            return []
        return [
            AvailableAction(action=m.action, targets=m.targets, roles=m.allowed_roles)
            for m in actions_from(defn, inst.state)
            if is_allowed(m.allowed_roles, held)
        ]

    # ================================================================ TRN-01
    def fire(
        self,
        instance: Instance | str,
        action: str,
        *,
        actor: str,
        roles: str | Any = None,
        idempotency_key: str | None = None,
        inputs: Mapping[str, Any] | None = None,
    ) -> FireResult:
        """TRN-01: execute the manual transition for `action`.

        actor             who is acting (SEC-01; the engine owns no users)
        roles             their roles, a string or an iterable of strings
        idempotency_key   TRN-04: a repeat with the same key returns the earlier
                          result and changes nothing
        inputs            PER-02: the caller's data for this action. Recorded on
                          the history row for audit; it is NOT part of ctx and the
                          UDF never sees it.
        """
        import time

        from workflow_engine.observability import classify, emit

        started = time.perf_counter()
        inst: Instance | None = None
        move: Transition | None = None
        to_state: str | None = None
        udf: str | None = None
        replayed = False
        trigger = "manual"
        result = "ok"
        error_code: str | None = None

        try:
            if not isinstance(actor, str) or not actor:
                raise TransitionError("actor must be a non-empty string")

            inst = self._resolve(instance)
            held = normalize_roles(roles)
            defn = self._definition(inst)

            # TRN-04: a replay is checked FIRST, before the terminal check. A retry
            # of a call that already succeeded must return the earlier result even
            # though the instance has since moved on (possibly into a terminal state).
            if idempotency_key is not None:
                earlier = self._find_replay(inst.id, idempotency_key)
                if earlier is not None:
                    if earlier.action != action:
                        raise TransitionError(
                            f"idempotency key '{idempotency_key}' was already used for action "
                            f"'{earlier.action}' on instance '{inst.id}'; a key cannot be reused "
                            f"for a different action"
                        )
                    replayed = True
                    udf = earlier.udf
                    to_state = earlier.to_state
                    trigger = earlier.trigger or "manual"
                    return self._replay(inst, earlier)

            # INS-04: terminal instances reject every action
            if inst.state in self._end_states(defn):
                raise TerminalInstanceState(inst.id, inst.state)

            # TRN-01
            move = transition_for(defn, inst.state, action)
            if move is None:
                raise TransitionNotAllowed(
                    inst.id, inst.state, action,
                    [m.action for m in actions_from(defn, inst.state)],
                )

            # TRN-02
            if not is_allowed(move.allowed_roles, held):
                raise NotAuthorized(inst.id, action, list(move.allowed_roles), sorted(held))

            trigger = "internal" if move.internal else "manual"
            udf = move.udf
            fired = self._apply(inst, defn, move, actor, held, idempotency_key, inputs)
            to_state = fired.to_state
            udf = fired.udf
            return fired
        except BaseException as exc:
            # OPS-03: one record per attempt, including a refusal or a failure.
            error_code = type(exc).__name__
            result = classify(exc)
            raise
        finally:
            emit(
                instance_id=inst.id if inst is not None else (
                    instance if isinstance(instance, str) else None
                ),
                workflow=inst.workflow if inst is not None else None,
                workflow_version=inst.workflow_version if inst is not None else None,
                action=action,
                trigger=trigger,
                actor=actor if isinstance(actor, str) else None,
                from_state=inst.state if inst is not None else None,
                to_state=to_state,
                udf=udf,
                duration_ms=(time.perf_counter() - started) * 1000,
                result=result,
                error_code=error_code,
                idempotent_replay=replayed,
                run_id=inst.run_id if inst is not None else None,
            )

    # ================================================================ TRN-05
    def _apply(
        self,
        inst: Instance,
        defn: Any,
        move: Transition,
        actor: str,
        held: frozenset[str],
        idempotency_key: str | None,
        inputs: Mapping[str, Any] | None = None,
    ) -> FireResult:
        call = UdfCall(
            instance_id=inst.id,
            workflow=inst.workflow,
            workflow_version=inst.workflow_version,
            from_state=inst.state,
            state_entry=inst.state_entered_at.isoformat(),
            udf_name=move.udf,
            targets=move.targets,
            actor=actor,
            roles=held,
            relations=frozenset(getattr(defn, "relations", {}) or {}),
        )

        # TRN-05: the UDF runs inside the same transaction as the state change,
        # so a crash mid-UDF leaves nothing half-applied. A UDF failure raises,
        # the scope rolls back, and we log the attempt outside it (TRN-06).
        try:
            with self._store.transaction() as tx:
                # Callbacks run in the SAME transaction, so one that raises undoes
                # the move exactly like a failing UDF would.
                #
                # ctx flows THROUGH the callbacks: `before`/`on_exit` may prepare
                # state that the UDF then sees, and `after`/`on_enter` may record
                # what happened, with their edits stored. Without this a callback
                # is only an observer.
                handle = EngineHandle(call, self._backend)
                cb_ctx = thaw(inst.ctx)
                internal = bool(getattr(move, "internal", False))
                self._run_callbacks(
                    move.before, cb_ctx, handle,
                    where=f"transition '{move.udf}' before",
                )
                if not internal:
                    # internal transitions never leave the state, so on_exit must
                    # not run. Firing it was a real bug: the hook exists to let a
                    # state release resources, and the state did not change.
                    self._run_callbacks(
                        self._state_callbacks(defn, inst.state, "on_exit"),
                        cb_ctx, handle,
                        where=f"state '{inst.state}' on_exit",
                    )

                outcome = execute_udf(self._registry, call, cb_ctx, self._backend)
                now = self._clock()

                # INTERNAL TRANSITION: the event is recorded but the instance does
                # not move. No state change, no on_enter/on_exit (there is no exit
                # or entry), no timer re-arm — but a history row, so the event is
                # still auditable. This is what "something happened here" means.
                if getattr(move, "internal", False):
                    internal_effects = tuple(
                        EffectRecord(kind=e.kind, payload=freeze(e.payload), key=e.key)
                        for e in outcome.effects
                    )
                    # An internal transition has no entry/exit, so no on_enter /
                    # on_exit — but its own `after` callbacks still run, and their
                    # ctx edits are stored just like a normal move.
                    internal_ctx = thaw(outcome.ctx)
                    self._run_callbacks(
                        move.after_callbacks, internal_ctx, handle,
                        where=f"internal transition '{move.udf}' after",
                    )
                    internal_history = HistoryEntry(
                        instance_id=inst.id,
                        from_state=inst.state,
                        to_state=inst.state,
                        trigger="internal",
                        actor=actor,
                        ctx=self._snapshot(internal_ctx),
                        at=now,
                        action=move.action,
                        udf=move.udf,
                        idempotency_key=idempotency_key,
                        inputs=freeze(inputs) if inputs is not None else None,
                        run_id=inst.run_id,
                    )
                    tx.update_state(
                        inst.id,
                        expected_state=inst.state,
                        new_state=inst.state,
                        ctx=internal_ctx,
                        at=now,
                    )
                    tx.append_history(internal_history)
                    if internal_effects:
                        tx.record_effects(internal_effects)
                    return FireResult(
                        instance=tx.get_instance(inst.id) or inst,
                        from_state=inst.state,
                        to_state=inst.state,
                        action=move.action,
                        udf=move.udf,
                        actor=actor,
                        effects=internal_effects,
                        history=internal_history,
                        parent_firings=(),
                    )
                effects = tuple(
                    EffectRecord(kind=e.kind, payload=freeze(e.payload), key=e.key)
                    for e in outcome.effects
                )

                # after / on_enter run BEFORE the write, so their ctx edits are part
                # of the same update_state and therefore persist atomically with the
                # move. Running them after the update would mean a second write, and
                # a crash between the two would leave an inconsistent row.
                final_ctx = thaw(outcome.ctx)
                self._run_callbacks(
                    move.after_callbacks, final_ctx, handle,
                    where=f"transition '{move.udf}' after",
                )
                self._run_callbacks(
                    self._state_callbacks(defn, outcome.target, "on_enter"),
                    final_ctx, handle,
                    where=f"state '{outcome.target}' on_enter",
                )

                history = HistoryEntry(
                    instance_id=inst.id,
                    from_state=inst.state,
                    to_state=outcome.target,
                    trigger="manual",
                    actor=actor,
                    ctx=self._snapshot(final_ctx),
                    at=now,
                    action=move.action,
                    udf=move.udf,
                    idempotency_key=idempotency_key,
                    inputs=freeze(inputs) if inputs is not None else None,
                    # SEC-06: the history row belongs to the same run as its instance
                    run_id=inst.run_id,
                )
                entering_end = outcome.target in self._end_states(defn)
                # PAR-09 at the shared commit step: this is the ONE place a manual
                # move into a terminal state is applied, so the rule holds for every
                # caller — top level, timer, or a UDF firing a child.
                if entering_end:
                    blocked = self._live_children(tx, inst.id)
                    if blocked:
                        raise ParentHasLiveChildren(inst.id, outcome.target, blocked)
                moved = tx.update_state(
                    inst.id,
                    expected_state=inst.state,
                    new_state=outcome.target,
                    ctx=final_ctx,
                    at=now,
                    # PER-02: reaching an end state flags the row as finished.
                    # Nothing is deleted, so this is how "done" is recorded.
                    completed=entering_end,
                    completion_reason=(
                        f"reached end state '{outcome.target}' via '{move.action}'"
                        if entering_end
                        else None
                    ),
                )
                tx.append_history(history)
                if effects:
                    tx.record_effects(effects)

                # PAR-05: the child's change and the parent's reaction commit
                # together. PAR-08: the child's row is already held, the parent
                # is touched second, which is the fixed order.
                parent_firings: list[Any] = fire_parent_transitions(
                    tx,
                    child=moved,
                    definition_for=self._instances.definition_for,
                    run_udf=self._run_parent_udf,
                    actor=actor,
                    now=now,
                    rearm=self._rearm_parent,
                    masker=self._masker,
                )

                # TIM-02: cancel the timer the old state armed, arm the new state's
                # (a self loop re-arms, TIM-04).
                if self._timers is not None:
                    rearm_after_transition(
                        self._timers,
                        before=inst,
                        after=moved,
                        definition_for=self._instances.definition_for,
                        now=now,
                    )
        except (TransitionRejected, ConcurrencyConflict) as exc:
            self._record_failure(inst, move, actor, exc, idempotency_key)
            raise

        return FireResult(
            instance=moved,
            from_state=inst.state,
            to_state=outcome.target,
            action=move.action,
            udf=move.udf,
            actor=actor,
            effects=effects,
            history=history,
            parent_firings=tuple(parent_firings),
        )

    def _live_children(self, tx: Any, instance_id: str) -> list[Instance]:
        """Children that have not finished, read in this transaction.

        Not currently used by the manual path: PAR-09 is enforced only for moves a
        child event caused (see instances/parents.py). A manual action may close a
        parent with live children — see the corner-case report, finding C6.1.
        """
        blocked: list[Instance] = []
        for child in tx.get_children(instance_id):
            defn = self._definition(child)
            if child.state not in {s.name for s in defn.states if s.is_end_state}:
                blocked.append(child)
        return blocked

    def _run_parent_udf(self, move: Any, parent: Instance, ctx: dict[str, Any]) -> ParentOutcome:
        """PAR-05: run the parent's child-event UDF under the normal contract.

        Returns the target AND the ctx/effects the UDF produced, so the parent's
        move stores them exactly like a normal transition would.
        """
        call = UdfCall(
            instance_id=parent.id,
            workflow=parent.workflow,
            workflow_version=parent.workflow_version,
            from_state=parent.state,
            state_entry=parent.state_entered_at.isoformat(),
            udf_name=move.udf,
            targets=tuple(move.targets),
            actor="system",  # TIM-03-style: the engine reacts, not a person
            roles=frozenset(),
            relations=frozenset(getattr(self._instances.definition_for(parent), "relations", {}) or {}),
        )
        outcome = execute_udf(self._registry, call, ctx, self._backend)
        effects = tuple(
            EffectRecord(kind=e.kind, payload=freeze(e.payload), key=e.key)
            for e in outcome.effects
        )
        return ParentOutcome(target=outcome.target, ctx=outcome.ctx, effects=effects)

    def _rearm_parent(self, before: Instance, after: Instance, now: Any) -> None:
        """TIM-02: a parent that moved must re-arm its timers like any transition."""
        if self._timers is not None:
            rearm_after_transition(
                self._timers,
                before=before,
                after=after,
                definition_for=self._instances.definition_for,
                now=now,
            )

    # ================================================================ TRN-04
    def _find_replay(self, instance_id: str, key: str) -> HistoryEntry | None:
        """A read, so no transaction is needed."""
        return self._store.find_by_idempotency_key(instance_id, key)

    def _replay(self, inst: Instance, earlier: HistoryEntry) -> FireResult:
        return FireResult(
            instance=inst,
            from_state=earlier.from_state or inst.state,
            to_state=earlier.to_state,
            action=earlier.action or "",
            udf=earlier.udf or "",
            actor=earlier.actor,
            replayed=True,
            history=earlier,
            parent_firings=(),
        )

    # ================================================================ callbacks
    def _run_callbacks(
        self, names: list[str] | tuple[str, ...], ctx: dict[str, Any], handle: Any, *, where: str
    ) -> None:
        """Run a callback list, if there is a registry to resolve it against."""
        if not names:
            return
        from workflow_engine.udf.callbacks import run_callbacks

        run_callbacks(self._callbacks, names, ctx, handle, where=where)

    @staticmethod
    def _state_callbacks(defn: Any, state_name: str, kind: str) -> list[str]:
        """`on_enter` / `on_exit` for a state, by name."""
        for state in getattr(defn, "states", ()):
            if state.name == state_name:
                return list(getattr(state, kind, ()) or ())
        return []

    def _record_failure(
        self,
        inst: Instance,
        move: Transition,
        actor: str,
        exc: BaseException,
        idempotency_key: str | None,
    ) -> None:
        """PER-03: written outside the transaction, so a rollback cannot hide it."""
        details: dict[str, Any] = {"targets": list(move.targets)}
        if self._masker is not None:
            # SEC-05: a future detail may carry a sensitive field; mask it now.
            details = self._masker(details)
        self._store.record_failed_attempt(
            FailedAttempt(
                instance_id=inst.id,
                workflow=inst.workflow,
                workflow_version=inst.workflow_version,
                from_state=inst.state,
                action=move.action,
                udf=move.udf,
                actor=actor,
                error=f"{type(exc).__name__}: {exc}",
                at=self._clock(),
                idempotency_key=idempotency_key,
                details=details,
                # SEC-06: a failure is attributable to the run that caused it
                run_id=inst.run_id,
            )
        )

    # ================================================================ internals
    def _resolve(self, instance: Instance | str) -> Instance:
        return instance if isinstance(instance, Instance) else self._instances.get_instance(instance)

    def _definition(self, inst: Instance) -> Any:
        return self._instances.definition_for(inst)

    @staticmethod
    def _end_states(defn: Any) -> set[str]:
        return {s.name for s in defn.states if s.is_end_state}
