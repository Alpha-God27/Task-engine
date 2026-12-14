"""INS-01 to INS-07: creating, reading and listing instances.

The service holds the RULES. It never touches a database: it talks to an
InstanceStore (an adapter) and to two things you inject:

    definitions  resolves a workflow name/version to a definition object. The
                 versioning service already does this
                 (resolve_for_new_instance / resolve_for_instance).
    clock        returns the current time (TIM-10, TIM-11). Defaults to UTC now.

A definition only needs three things for this section:

    .name, .version
    .states, each with `.name`, `.is_start_state`, `.is_end_state`

which is exactly what schema.WorkflowDefinition provides. `README`-style duck
typing keeps this package free of an import on schema.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from workflow_engine.instances.errors import (
    InstanceNotFound,
    InvalidInstance,
    InvalidRelation,
    InvalidStartState,
    ParentNotActive,
    TerminalInstanceState,
)
from workflow_engine.instances.model import (
    DEFAULT_MAX_CTX_BYTES,
    HistoryEntry,
    Instance,
    check_instance_id,
    check_run_id,
    check_workflow_name,
    check_version,
    normalize_ctx,
)
from workflow_engine.instances.store import InstanceFilter, InstanceStore, Page


class DefinitionResolver(Protocol):
    """What the service needs from the versioning layer."""

    def resolve_for_new_instance(self, name: str) -> Any:
        """VER-05: the latest published version, ready to use."""
        ...

    def resolve_for_instance(self, ref: Any) -> Any:
        """VER-06: exactly one pinned version."""
        ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# small helpers over an opaque definition
# --------------------------------------------------------------------------
def _states(defn: Any) -> list[Any]:
    return list(defn.states)


def _start_states(defn: Any) -> list[str]:
    return [s.name for s in _states(defn) if s.is_start_state]


def _end_states(defn: Any) -> set[str]:
    return {s.name for s in _states(defn) if s.is_end_state}


@dataclass(frozen=True)
class Created:
    """What create_instance returns: the instance and its first history row."""

    instance: Instance
    history: HistoryEntry


class InstanceService:
    def __init__(
        self,
        store: InstanceStore,
        definitions: DefinitionResolver,
        *,
        clock: Callable[[], datetime] = _utc_now,
        max_ctx_bytes: int = DEFAULT_MAX_CTX_BYTES,
        id_factory: Callable[[], str] | None = None,
        masker: Any = None,
    ) -> None:
        self._store = store
        self._definitions = definitions
        # TIM-11: an explicit clock is honoured; None falls back to UTC now so a
        # caller that passes clock=None does not end up with a NoneType call.
        self._clock = clock if clock is not None else _utc_now
        self._max_ctx_bytes = max_ctx_bytes
        self._new_id = id_factory or (lambda: uuid.uuid4().hex)
        # SEC-05: applied to stored snapshots only; the live ctx is untouched.
        self._masker = masker
        # TIM-02: with a timer store, entering the start state arms its timers.
        self._timers: Any = None

    def _snapshot(self, ctx: Any) -> Any:
        """The value written to history: masked when a masker is configured."""
        return self._masker(ctx) if self._masker is not None else ctx

    def use_timers(self, timers: Any) -> None:
        """TIM-02: arm timers for start states too, not only for transitions."""
        self._timers = timers

    def now(self) -> datetime:
        """TIM-11: the service's clock, for callers that must stamp a row with the
        same time base the service uses (e.g. an audited ctx rewrite)."""
        return self._clock()

    # ================================================================ INS-01
    def create_instance(
        self,
        workflow: str,
        *,
        ctx: Mapping[str, Any] | None = None,
        parent_id: str | None = None,
        relation: str | None = None,
        start_state: str | None = None,
        actor: str = "system",
        instance_id: str | None = None,
        run_id: str | None = None,
    ) -> Created:
        """INS-01: create a root instance, or a child under a parent and relation.

        INS-02: start_state is optional when the definition has exactly one start
        state, and required when it has more than one.
        INS-07: ctx must be a JSON object within the size limit.
        SEC-06: run_id scopes the instance (and its history) to one run. A child
        inherits its parent's run when it is not given one explicitly, so a run
        stays one coherent pile.
        """
        check_workflow_name(workflow)
        if not isinstance(actor, str) or not actor:
            raise InvalidInstance("actor must be a non-empty string")
        if run_id is not None:
            check_run_id(run_id)

        resolved = self._definitions.resolve_for_new_instance(workflow)  # NoPublishedVersion
        defn = resolved.definition
        state = self._pick_start_state(defn, start_state, workflow)
        frozen_ctx = normalize_ctx(ctx, max_bytes=self._max_ctx_bytes)

        parent = None
        if parent_id is not None or relation is not None:
            parent = self._check_child(parent_id, relation, workflow, defn)
            # SEC-06: a child belongs to the same run as its parent
            if run_id is None:
                run_id = parent.run_id

        now = self._clock()
        # PER-02 / INS-04: a definition whose start state is ALSO an end state
        # produces a finished instance at birth. The store already round-trips the
        # `completed` flag (insert_instance writes it precisely for this case), but
        # nothing set it here, so such an instance was NOT terminal: `is_terminal`
        # only checked the flag or the state name, and a later fire could move it
        # out of an end state. Recording the flag at creation is what makes
        # "created in an end state" mean what it says.
        starts_in_end = state in _end_states(defn)
        instance = Instance(
            id=check_instance_id(instance_id) if instance_id is not None else self._new_id(),
            workflow=workflow,
            workflow_version=_version_of(resolved, defn),
            state=state,
            ctx=frozen_ctx,
            parent_id=parent_id,
            relation=relation,
            state_entered_at=now,
            created_at=now,
            updated_at=now,
            run_id=run_id,
            completed=starts_in_end,
            completed_at=now if starts_in_end else None,
            completion_reason=(
                f"created directly in end state '{state}'" if starts_in_end else None
            ),
        )
        history = HistoryEntry(
            instance_id=instance.id,
            from_state=None,
            to_state=state,
            trigger="create",
            actor=actor,
            # SEC-05: the stored snapshot is masked; `instance.ctx` stays live.
            ctx=self._snapshot(instance.ctx),
            at=now,
            run_id=run_id,
        )
        self._store.insert_instance(instance, history=history)

        # TIM-02: a start state may itself have a timer transition.
        if self._timers is not None:
            from workflow_engine.instances.timer_rules import arm_timers

            arm_timers(
                self._timers,
                instance=instance,
                definition_for=self._definition_for,
                now=now,
            )
        return Created(instance, history)

    # ================================================================ INS-02
    @staticmethod
    def _pick_start_state(defn: Any, requested: str | None, workflow: str) -> str:
        starts = _start_states(defn)
        if not starts:
            raise InvalidStartState(
                f"workflow '{workflow}' declares no start state, so no instance can begin"
            )
        if requested is not None:
            if requested not in starts:
                raise InvalidStartState(
                    f"'{requested}' is not a start state of '{workflow}'; "
                    f"the start states are {starts}"
                )
            return requested
        if len(starts) == 1:
            return starts[0]
        raise InvalidStartState(
            f"workflow '{workflow}' has {len(starts)} start states {starts}; "
            "pass start_state to choose one"
        )

    # ================================================================ INS-01
    def _check_child(
        self, parent_id: str | None, relation: str | None, workflow: str, defn: Any
    ) -> Instance:
        if parent_id is None:
            raise InvalidRelation("a child needs a parent_id; a root instance needs neither")
        if relation is None:
            raise InvalidRelation("a child needs a relation")
        check_instance_id(parent_id)
        if not isinstance(relation, str) or not relation:
            raise InvalidRelation("relation must be a non-empty string")

        parent = self._store.get_instance(parent_id)
        if parent is None:
            raise InstanceNotFound(parent_id)

        # PAR-02: children may be created only while the parent is in a state
        # that allows it. A finished parent cannot acquire new children.
        parent_defn = self._definition_for(parent)
        end_states = {s.name for s in _states(parent_defn) if s.is_end_state}
        if parent.state in end_states:
            raise ParentNotActive(parent.id, parent.state)

        # DEF-07: the PARENT's definition declares which relations it may use,
        # and to which workflow each points (VAL-14).
        declared = getattr(parent_defn, "relations", None) or {}
        if isinstance(declared, Mapping):
            target = declared.get(relation)
        else:
            target = relation if relation in declared else None
        if target is None:
            raise InvalidRelation(
                f"workflow '{parent.workflow}' does not declare relation '{relation}'; "
                f"it declares {sorted(declared.keys() if isinstance(declared, Mapping) else declared)}"
            )
        if target != workflow:
            raise InvalidRelation(
                f"parent '{parent.id}' declares relation '{relation}' for workflow "
                f"'{target}', not '{workflow}'"
            )
        return parent

    # ================================================================ INS-04
    def definition_for(self, instance: Instance) -> Any:
        """The definition this instance is pinned to (VER-06)."""
        return self._definition_for(instance)

    def _definition_for(self, instance: Instance) -> Any:
        return self._definitions.resolve_for_instance(
            _Ref(instance.workflow, instance.workflow_version)
        ).definition

    def is_terminal(self, instance: Instance) -> bool:
        """INS-04: an instance is terminal when it is flagged, or its state is an
        end state.

        PER-02: `completed` is the durable record, so it wins even if a definition
        were later edited to rename its end states.
        """
        if instance.completed:
            return True
        return instance.state in _end_states(self._definition_for(instance))

    def ensure_not_terminal(self, instance: Instance) -> None:
        """INS-04: terminal instances reject every action."""
        if self.is_terminal(instance):
            raise TerminalInstanceState(instance.id, instance.state)

    # ================================================================ INS-05
    def get_instance(self, instance_id: str) -> Instance:
        check_instance_id(instance_id)
        inst = self._store.get_instance(instance_id)
        if inst is None:
            raise InstanceNotFound(instance_id)
        return inst

    def get_history(self, instance_id: str) -> list[HistoryEntry]:
        """INS-05: every history row, oldest first. Raises if the instance is unknown."""
        self.get_instance(instance_id)
        return self._store.get_history(instance_id)

    def list_history(
        self, *, run_id: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[HistoryEntry]:
        """SEC-06: history rows across instances, optionally scoped to one run.

        This is what a run report reads: every transition that happened in run X,
        without first collecting the instance ids.
        """
        if run_id is not None:
            check_run_id(run_id)
        return self._store.list_history(run_id=run_id, limit=limit, offset=offset)

    def list_runs(self) -> list[str]:
        """SEC-06: every distinct run id present, newest first.

        Convenience for a console or a report: "which runs exist, and which one do
        I want to look at?"
        """
        page = self._store.list_instances(InstanceFilter(), limit=None)
        seen: dict[str, Any] = {}
        for inst in page:
            if inst.run_id is not None and inst.run_id not in seen:
                seen[inst.run_id] = inst.created_at
        return sorted(seen, key=lambda r: seen[r], reverse=True)

    def list_failed_attempts(self, *, run_id: str | None = None):
        """SEC-06: failures, optionally scoped to one run."""
        if run_id is not None:
            check_run_id(run_id)
        return self._store.list_failed_attempts(run_id=run_id)

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        """INS-05: children of an instance, optionally filtered to one relation."""
        self.get_instance(instance_id)
        return self._store.get_children(instance_id, relation)

    # ================================================================ INS-06
    def list_instances(
        self,
        *,
        workflow: str | None = None,
        version: int | None = None,
        state: str | None = None,
        parent_id: str | None = None,
        relation: str | None = None,
        terminal: bool | None = None,
        run_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> Page:
        """INS-06: list and filter, with pagination.

        `terminal=True/False` is resolved here into concrete end-state names,
        because a store does not know which states are end states. It needs
        `workflow` so the right definition can be looked up.

        `run_id` scopes the listing to one run (SEC-06), which is how two
        executions of the same workflow stay separate.
        """
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise InvalidInstance(f"limit must be a positive integer, got {limit!r}")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise InvalidInstance(f"offset must be zero or more, got {offset!r}")
        if version is not None:
            check_version(version)
        if run_id is not None:
            check_run_id(run_id)

        states: tuple[str, ...] = ()
        if terminal is not None:
            if workflow is None or version is None:
                raise InvalidInstance(
                    "filtering by terminal needs both workflow and version, "
                    "so the definition's end states are known"
                )
            defn = self._definitions.resolve_for_instance(_Ref(workflow, version)).definition
            ends = _end_states(defn)
            if terminal:
                states = tuple(sorted(ends))
            else:
                states = tuple(sorted({s.name for s in _states(defn)} - ends))
            if state is not None:
                states = tuple(s for s in states if s == state)

        flt = InstanceFilter(
            workflow=workflow,
            version=version,
            state=state,
            parent_id=parent_id,
            relation=relation,
            states=states,
            run_id=run_id,
        )
        return self._store.list_instances(flt, limit=limit, offset=offset)

    # ================================================================ INS-05
    def get_instances(self, ids: Sequence[str]) -> list[Instance]:
        return self._store.get_instances(list(ids))


@dataclass(frozen=True)
class _Ref:
    """The (name, version) pair versioning's resolve_for_instance accepts."""

    name: str
    version: int

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"


def _version_of(resolved: Any, defn: Any) -> int:
    """The pinned version, taken from the resolved ref or the definition itself."""
    ref = getattr(resolved, "ref", None)
    version = getattr(ref, "version", None)
    if version is None:
        version = getattr(defn, "version", None)
    check_version(version)
    return version
