"""PAR-05, PAR-08, PAR-09, PAR-12: keeping parents in step with their children.

The rules, in one place:

PAR-05  a child state change triggers the parent's child-event transitions, in
        the SAME transaction as the child's own change.
PAR-08  lock order is child first, then parent. We are already holding the
        child's row when we touch the parent, which is that order.
PAR-09  a parent cannot enter a terminal state while any child is non-terminal.
PAR-12  concurrent child completions must fire the parent's join exactly once.
        The parent's optimistic expected-state check is what guarantees it: the
        first completion moves the parent, every later one sees a stale state
        and finds no matching child-event transition.

Everything here reads through the transaction, so it is inside the same unit of
work as the child's state change (TRN-05).

A parent move is a state change like any other, so this module also does what the
normal transition path does for one (TRN-05):
  * keeps the parent UDF's ctx  — a UDF that mutates ctx must see it stored
  * keeps the parent UDF's effects — an enqueued effect must reach the outbox
  * re-arms the parent's timers — entering a timed state arms its timer
That last part matters most: without it a parent that moves into a state with a
timer transition would sit there forever.

Propagation is RECURSIVE (PAR-05 follows the tree upwards):
a grandchild's change moves its parent, and that parent's own move is itself a
"child change" for the next level up, so the grandparent is evaluated too. The
walk climbs `parent_id` until a root, an instance with no matching child-event
transition, or somebody who does not actually move. Two guards keep it safe:

  * PAR-15 depth cap   — a mis-declared `relation` graph is bounded by
    MAX_PROPAGATION_DEPTH, so a cycle cannot spin forever.
  * visited set        — an instance is never evaluated twice in one upward walk,
    which is also what stops a self-parented row from looping.

The whole climb happens inside the one transaction, so a child change and every
ancestor reaction it causes commit or roll back together (TRN-05).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from workflow_engine.instances.model import HistoryEntry, Instance, freeze, thaw
from workflow_engine.instances.store import EffectRecord


#: PAR-15: how far one child change may climb the tree. VAL-15 caps a workflow's
#: relation nesting at 5, so 5 levels of ancestors is the deepest a well-formed
#: graph can need; the guard exists for a malformed one.
MAX_PROPAGATION_DEPTH = 5


@dataclass(frozen=True)
class ParentFiring:
    """One parent child-event transition that ran because a child changed."""

    parent_id: str
    from_state: str
    to_state: str
    relation: str
    udf: str
    #: 1 for the immediate parent, 2 for the grandparent, and so on.
    depth: int = 1


@dataclass(frozen=True)
class ParentOutcome:
    """What a parent UDF returned, under the normal UDF contract.

    `target` is the new state; `ctx` and `effects` are what the UDF produced and
    must be committed with the parent's move.
    """

    target: str
    ctx: dict[str, Any]
    effects: tuple[EffectRecord, ...] = ()


def child_event_transitions(defn: Any, state: str, relation: str) -> list[Any]:
    """PAR-05: the parent's child-event transitions leaving `state` for `relation`."""
    out = []
    for move in getattr(defn, "transitions", ()):
        if getattr(move, "trigger", None) != "child-event":
            continue
        if state not in tuple(getattr(move, "from_states", ()) or ()):
            continue
        if getattr(move, "relation", None) != relation:
            continue
        out.append(move)
    return out


def has_non_terminal_children(tx: Any, parent_id: str, definition_for: Any) -> list[Instance]:
    """PAR-09: the parent's children that have not finished yet."""
    blocked = []
    for child in tx.get_children(parent_id):
        defn = definition_for(child)
        if child.state not in {s.name for s in defn.states if s.is_end_state}:
            blocked.append(child)
    return blocked


def _as_outcome(raw: Any) -> ParentOutcome:
    """Accept either a bare target string or a ParentOutcome.

    `run_udf` has historically returned just the target (`-> target_state`), and a
    test and the docs still rely on that. Wrapping it here keeps that call shape
    working while the richer form carries ctx and effects.
    """
    if isinstance(raw, ParentOutcome):
        return raw
    return ParentOutcome(target=str(raw), ctx={})


def fire_parent_transitions(
    tx: Any,
    *,
    child: Instance,
    definition_for: Any,
    run_udf: Callable[[Any, Instance, dict[str, Any]], Any],
    actor: str,
    now: Any,
    rearm: Callable[[Instance, Instance, Any], None] | None = None,
    max_depth: int = MAX_PROPAGATION_DEPTH,
    masker: Any = None,
) -> list[ParentFiring]:
    """PAR-05: run the parent's child-event transitions, then climb to the root.

    `run_udf(move, parent_instance, ctx) -> ParentOutcome | str` is supplied by
    the caller so the UDF contract is enforced by the same code path as a normal
    transition. `rearm(before, after, now)` (optional) re-arms a moved instance's
    timers for its new state.

    Returns every transition that fired, immediate parent first, each tagged with
    its `depth`. Never creates a second instance.
    """
    fired: list[ParentFiring] = []
    #: instances already evaluated in this walk, so a malformed cycle terminates
    visited: set[str] = {child.id}

    current = child
    for depth in range(1, max_depth + 1):
        if current.parent_id is None or current.relation is None:
            break                       # a root: nothing above it
        if current.parent_id in visited:
            break                       # a cycle in parent_id; stop rather than spin
        visited.add(current.parent_id)

        # PAR-08: we already hold the child; the parent is locked after it.
        parent = tx.get_instance(current.parent_id)
        if parent is None:
            break

        parent_defn = definition_for(parent)
        moves = child_event_transitions(parent_defn, parent.state, current.relation)
        if not moves:
            break                       # this level does not react; nothing above it can

        moved_parent, se_fired = _fire_one_level(
            tx,
            parent=parent,
            parent_defn=parent_defn,
            moves=moves,
            relation=current.relation,
            entering_from=current,
            run_udf=run_udf,
            actor=actor,
            now=now,
            rearm=rearm,
            depth=depth,
            definition_for=definition_for,
            masker=masker,
        )
        fired.extend(se_fired)
        if moved_parent is None:
            break                       # PAR-09 held this level back; stop climbing
        # The parent that just moved is now the "child" for the level above it.
        current = moved_parent

    return fired


def _fire_one_level(
    tx: Any,
    *,
    parent: Instance,
    parent_defn: Any,
    moves: list[Any],
    relation: str,
    entering_from: Instance,
    run_udf: Callable[[Any, Instance, dict[str, Any]], Any],
    actor: str,
    now: Any,
    rearm: Callable[[Instance, Instance, Any], None] | None,
    depth: int,
    definition_for: Callable[[Any], Any],
    masker: Any = None,
) -> tuple[Instance | None, list[ParentFiring]]:
    """Fire every child-event transition for ONE parent, at ONE depth.

    Returns the parent as it now stands (so the caller can climb another level),
    or None when no transition actually moved it.
    """
    import time

    from workflow_engine.observability import emit

    end_states = {s.name for s in parent_defn.states if s.is_end_state}
    fired: list[ParentFiring] = []
    moved: Instance | None = None

    for move in moves:
        started = time.perf_counter()
        from_state_before = parent.state
        try:
            outcome = _as_outcome(run_udf(move, parent, thaw(parent.ctx)))
        except BaseException as exc:
            # OPS-03: a child-event UDF that raises is its own failed attempt.
            emit(
                instance_id=parent.id,
                workflow=parent.workflow,
                workflow_version=parent.workflow_version,
                action=None,
                trigger="child-event",
                actor=actor,
                from_state=from_state_before,
                to_state=None,
                udf=move.udf,
                duration_ms=(time.perf_counter() - started) * 1000,
                result="failed",
                error_code=type(exc).__name__,
                run_id=parent.run_id,
            )
            raise
        target = outcome.target
        # PAR-09: a parent cannot enter a terminal state while children remain.
        # The child's own change still commits; only the parent's move is skipped,
        # because a rule about the parent must not undo a legitimate child step.
        if target in end_states and has_non_terminal_children(tx, parent.id, definition_for):
            emit(
                instance_id=parent.id,
                workflow=parent.workflow,
                workflow_version=parent.workflow_version,
                action=None,
                trigger="child-event",
                actor=actor,
                from_state=from_state_before,
                to_state=target,
                udf=move.udf,
                duration_ms=(time.perf_counter() - started) * 1000,
                result="rejected",
                error_code="ParentHasLiveChildren",
                run_id=parent.run_id,
            )
            continue
        from_state = parent.state
        # TIM-07: capture the entry time AND counter BEFORE update_state overwrites
        # them. The timer cancel step matches on the token built from both.
        state_entered_before = parent.state_entered_at
        entry_seq_before = parent.entry_seq
        entering_end = target in end_states
        # The UDF's ctx is the new stored ctx. An empty ctx from a bare-string
        # return means "no change", so keep the parent's existing ctx.
        new_ctx = outcome.ctx if outcome.ctx else parent.ctx
        # PAR-12: the expected-state check makes the second concurrent completion
        # fail here rather than fire the join twice.
        parent = tx.update_state(
            parent.id,
            expected_state=from_state,
            new_state=target,
            ctx=new_ctx,
            at=now,
            # PER-02: a parent finishing via a child-event is flagged, not removed
            completed=entering_end,
            completion_reason=(
                f"child-event '{move.udf}' moved it to '{target}'"
                if entering_end
                else None
            ),
        )
        moved = parent
        # PER-02: a child-event move is a state change like any other, so it must
        # leave a history row in the SAME transaction. Without this the parent's
        # state jumps in workflow_instance with nothing in instance_history to
        # explain it.
        tx.append_history(
            HistoryEntry(
                instance_id=parent.id,
                from_state=from_state,
                to_state=target,
                trigger="child-event",
                actor=actor,
                # SEC-05: masked snapshot; the live ctx above is untouched.
                ctx=masker(parent.ctx) if masker is not None else freeze(parent.ctx),
                at=now,
                udf=move.udf,
                # SEC-06: a parent's reaction belongs to the parent's own run
                run_id=parent.run_id,
            )
        )
        # UDF-10: effects enqueued by the parent's UDF belong in the outbox, in
        # the same transaction, exactly like a normal transition.
        if outcome.effects:
            tx.record_effects(list(outcome.effects))
        # TIM-02: the parent moved, so cancel what its old state armed and arm the
        # new state's timers. Skipped only when the caller gives no rearm hook.
        if rearm is not None:
            before = Instance(
                id=parent.id,
                workflow=parent.workflow,
                workflow_version=parent.workflow_version,
                state=from_state,
                ctx=new_ctx,
                parent_id=parent.parent_id,
                relation=parent.relation,
                # TIM-07: the cancel step matches on the ENTRY TOKEN, so `before`
                # must carry the PARENT's previous state_entered_at, not the child's.
                # Using the child's timestamp cancelled the wrong entry, leaving the
                # parent's real timer pending after it had become terminal.
                state_entered_at=state_entered_before,
                created_at=parent.created_at,
                updated_at=parent.updated_at,
                # TIM-07: `before` is only used to build the cancel token, and that
                # token includes the entry sequence, so it must be the parent's own
                # pre-move counter, not a default of 0.
                entry_seq=entry_seq_before,
            )
            rearm(before, parent, now)
        fired.append(
            ParentFiring(
                parent_id=parent.id,
                from_state=from_state,
                to_state=target,
                relation=relation,
                udf=move.udf,
                depth=depth,
            )
        )
        # OPS-03: a child-event move is a transition like any other.
        emit(
            instance_id=parent.id,
            workflow=parent.workflow,
            workflow_version=parent.workflow_version,
            action=None,
            trigger="child-event",
            actor=actor,
            from_state=from_state,
            to_state=target,
            udf=move.udf,
            duration_ms=(time.perf_counter() - started) * 1000,
            result="ok",
            run_id=parent.run_id,
        )
    return moved, fired
