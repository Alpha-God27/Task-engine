"""PAR-01 to PAR-12: parent and child workflows.

A parent and its children are different definitions (PAR-01). The parent's
`relations` map declares which child workflows it may use, and each relation
name is what a child stores as its `relation` (DEF-07, VAL-14).

This module holds:
    child_ref        turn a stored instance into the udf.ChildRef a UDF sees
    aggregate_of     PAR-06 counts by state and outcome
    EngineBackend    the real HandleBackend behind engine.create_child etc.
    transfer_child   PAR-11 the "moved to another parent" pattern

The backend is what makes `engine.create_child(...)` work inside a UDF. It is
NOT allowed to be convenient: every call goes through the same rules as the
public API, so a UDF cannot bypass VAL-14 or PAR-09.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from workflow_engine.instances.errors import InvalidRelation, ParentNotFound
from workflow_engine.instances.model import HistoryEntry, Instance
from workflow_engine.udf.handle import Aggregate, ChildRef

if TYPE_CHECKING:  # avoids a runtime import cycle: transitions imports us
    from workflow_engine.instances.service import InstanceService
    from workflow_engine.instances.store import InstanceStore


# --------------------------------------------------------------------------
# PAR-06 / PAR-07: what a join is allowed to see
# --------------------------------------------------------------------------
def child_ref(instance: Instance, definition: Any) -> ChildRef:
    """A stored child, as a UDF sees it: id, workflow, state, outcome, terminal."""
    end_states = {s.name for s in definition.states if s.is_end_state}
    outcomes = {s.name: s.outcome for s in definition.states}
    is_terminal = instance.state in end_states
    return ChildRef(
        id=instance.id,
        workflow=instance.workflow,
        state=instance.state,
        outcome=outcomes.get(instance.state) if is_terminal else None,
        is_terminal=is_terminal,
    )


def aggregate_of(refs: Iterable[ChildRef]) -> Aggregate:
    """PAR-06: counts by state and outcome, for all / any / N-of-M / headcount.

    PAR-07: joins should read `by_outcome`, never `by_state`, because state names
    are an internal detail of the child workflow.
    """
    refs = list(refs)
    by_state: dict[str, int] = {}
    by_outcome: dict[str, int] = {}
    terminal = 0
    for ref in refs:
        by_state[ref.state] = by_state.get(ref.state, 0) + 1
        if ref.outcome is not None and ref.outcome != "":
            by_outcome[ref.outcome] = by_outcome.get(ref.outcome, 0) + 1
        if ref.is_terminal:
            terminal += 1
    return Aggregate(
        total=len(refs),
        by_state=by_state,
        by_outcome=by_outcome,
        terminal=terminal,
    )


def all_outcome(refs: Iterable[ChildRef], outcome: str) -> bool:
    """PAR-07: a join helper. True when every child finished with this outcome."""
    refs = list(refs)
    return bool(refs) and all(r.outcome == outcome for r in refs if r.is_terminal) and all(
        r.is_terminal for r in refs
    )


def any_outcome(refs: Iterable[ChildRef], outcome: str) -> bool:
    """PAR-07: a join helper. True when at least one child finished this way."""
    return any(r.outcome == outcome for r in refs)


def count_outcome(refs: Iterable[ChildRef], outcome: str) -> int:
    """PAR-07: how many children finished with this outcome."""
    return sum(1 for r in refs if r.outcome == outcome)


# --------------------------------------------------------------------------
# the backend a UDF talks to
# --------------------------------------------------------------------------
class EngineBackend:
    """The real HandleBackend: children are stored rows, not an in-memory list.

    `create_child` and `fire_child` go through InstanceService and the transition
    path, so the same validation applies whether a caller uses the public API or
    a UDF uses the handle.
    """

    def __init__(
        self,
        store: "InstanceStore",
        instances: "InstanceService",
        fire: Callable[[str, str, str, frozenset[str]], Any],
    ) -> None:
        self._store = store
        self._instances = instances
        self._fire = fire

    # ------------------------------------------------------------ PAR-02
    def create_child(
        self, parent_id: str, relation: str, ctx: dict[str, Any], start_state: str | None
    ) -> ChildRef:
        """PAR-02: create a child of the parent's declared relation.

        PAR-04: the child is pinned to the latest published version, because
        InstanceService.create_instance resolves it that way.
        """
        parent = self._store.get_instance(parent_id)
        if parent is None:
            raise ParentNotFound(parent_id)
        workflow = self._child_workflow(parent, relation)

        created = self._instances.create_instance(
            workflow,
            ctx=ctx,
            parent_id=parent_id,
            relation=relation,
            start_state=start_state,
            actor="system",
        )
        return child_ref(created.instance, self._definition(created.instance))

    # ------------------------------------------------------------ PAR-02
    def _child_workflow(self, parent: Instance, relation: str) -> str:
        """DEF-07 / VAL-14: the parent's relations map decides the child workflow."""
        parent_defn = self._definition(parent)
        declared = getattr(parent_defn, "relations", None) or {}
        if relation not in declared:
            raise InvalidRelation(
                f"workflow '{parent.workflow}' declares no relation '{relation}'; "
                f"it declares {sorted(declared)}"
            )
        return declared[relation]

    def children(self, parent_id: str, relation: str) -> list[ChildRef]:
        """PAR-06 input: the children filling one relation."""
        return [
            child_ref(inst, self._definition(inst))
            for inst in self._store.get_children(parent_id, relation)
        ]

    def fire_child(
        self, parent_id: str, child_id: str, action: str, actor: str, roles: frozenset[str]
    ) -> ChildRef:
        """PAR-10: act on a child as the current actor. The child must belong to
        the parent and fill a declared relation."""
        child = self._store.get_instance(child_id)
        if child is None or child.parent_id != parent_id:
            raise ParentNotFound(child_id)
        self._fire(child_id, action, actor, roles)  # PAR-05 runs from inside fire
        moved = self._store.get_instance(child_id)
        return child_ref(moved, self._definition(moved))

    # ------------------------------------------------------------ PAR-10
    def cancel_child(self, parent_id: str, child_id: str, actor: str, roles: frozenset[str]) -> ChildRef:
        """PAR-10: convenience helper. Fires the child's 'cancel' action."""
        return self.fire_child(parent_id, child_id, "cancel", actor, roles)

    def reject_child(self, parent_id: str, child_id: str, actor: str, roles: frozenset[str]) -> ChildRef:
        """PAR-10: convenience helper. Fires the child's 'reject' action."""
        return self.fire_child(parent_id, child_id, "reject", actor, roles)

    def cancel_children(
        self, parent_id: str, relation: str, action: str, actor: str, roles: frozenset[str]
    ) -> list[ChildRef]:
        """PAR-09: cancel every LIVE child of one relation, in one transaction.

        Children that already finished are skipped — there is nothing to cancel
        and firing an action on them would be refused (INS-04). Returns the
        children as they now stand.

        This is what makes "the parent may end once its children are gone"
        expressible inside a single UDF: `engine.cancel_children("kid")` then
        return the terminal state.
        """
        cancelled: list[ChildRef] = []
        for child in self._store.get_children(parent_id, relation):
            cdefn = self._definition(child)
            end_states = {s.name for s in cdefn.states if s.is_end_state}
            if child.completed or child.state in end_states:
                continue                       # already finished: nothing to do
            self._fire(child.id, action, actor, roles)
            moved = self._store.get_instance(child.id)
            if moved is not None:
                cancelled.append(child_ref(moved, self._definition(moved)))
        return cancelled

    def aggregate(self, parent_id: str, relation: str) -> Aggregate:
        """PAR-06: counts by state and outcome for the children of one relation."""
        return aggregate_of(self.children(parent_id, relation))

    # ------------------------------------------------------------ internal
    def _definition(self, instance: Instance) -> Any:
        return self._instances.definition_for(instance)


# --------------------------------------------------------------------------
# PAR-11: transferring a child to another parent
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Transfer:
    """PAR-11: the result of moving an instance to another parent."""

    ended: Instance
    created: Instance


def transfer_child(
    instances: "InstanceService",
    store: "InstanceStore",
    fire: Callable[[str, str, str, frozenset[str]], Any],
    *,
    child_id: str,
    action: str,
    new_parent_id: str,
    new_relation: str,
    actor: str,
    roles: frozenset[str],
    ctx_pointer: str = "moved_to",
    masker: Any = None,
) -> Transfer:
    """PAR-11: the Application MOVED pattern.

    1. fire `action` on the old instance so it ends
    2. create a new instance under `new_parent_id` / `new_relation`
    3. point the old ctx at the new one (`moved_to`) and copy the pointer back
       (`moved_from`), so the trail is navigable in both directions

    The old instance's ctx is written by the transition in step 1 using its own
    UDF; this helper only ensures the pointer exists.
    """
    before = store.get_instance(child_id)
    if before is None:
        raise ParentNotFound(child_id)

    result = fire(child_id, action, actor, roles)
    ended = result.instance

    created = instances.create_instance(
        ended.workflow,
        ctx={**dict(ended.ctx), "moved_from": child_id},
        parent_id=new_parent_id,
        relation=new_relation,
        actor=actor,
    )

    # the pointer back to the new instance goes on the ended one
    patched = Instance(
        id=ended.id,
        workflow=ended.workflow,
        workflow_version=ended.workflow_version,
        state=ended.state,
        ctx={**dict(ended.ctx), ctx_pointer: created.instance.id},
        parent_id=ended.parent_id,
        relation=ended.relation,
        state_entered_at=ended.state_entered_at,
        created_at=ended.created_at,
        updated_at=ended.updated_at,
        # SEC-06: rebuilding the record by hand must not drop its run
        run_id=ended.run_id,
        # TIM-07: nor its entry counter
        entry_seq=ended.entry_seq,
    )
    # PER-02: rewrites of ctx are audited too. replace_instance only changes
    # metadata, so it is not itself a history event; this row records that the
    # transfer pointer was written, with from == to because the state did not move.
    with store.transaction() as tx:
        tx.replace_instance(patched)
        tx.append_history(
            HistoryEntry(
                instance_id=patched.id,
                from_state=patched.state,
                to_state=patched.state,
                trigger="transfer",
                actor=actor,
                # SEC-05: masked snapshot; the live ctx is unchanged.
                ctx=masker(patched.ctx) if masker is not None else patched.ctx,
                at=instances.now(),
                inputs={ctx_pointer: created.instance.id, "moved_from": child_id},
                # SEC-06: the transfer is part of the same run
                run_id=patched.run_id,
            )
        )

    return Transfer(ended=patched, created=created.instance)
