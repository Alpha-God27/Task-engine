"""UDF-05 and UDF-10: the only things a UDF can see and do.

A UDF gets two arguments: a private copy of the instance's ctx, and an
EngineHandle. The handle exposes a fixed, narrow set of operations. It holds
no database connection; everything goes through a HandleBackend that the
engine supplies (and that runs inside the instance's transaction).

UDF-10 support: external side effects are either idempotent (use
idempotency_key() as the key you send to the outside system) or go through the
outbox (enqueue_effect()). Effects enqueued by a UDF that later fails are
thrown away together with the rest of the attempt.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from workflow_engine.udf.errors import UdfContractError, UndeclaredRelationError


@dataclass(frozen=True)
class UdfCall:
    """Everything the engine knows about one UDF execution."""

    instance_id: str
    workflow: str
    workflow_version: int
    from_state: str
    state_entry: str  # unique token for this entry into from_state (timestamp or sequence)
    udf_name: str
    targets: tuple[str, ...]  # the transition's allowed target states (UDF-04)
    actor: str
    roles: frozenset[str] = frozenset()
    relations: frozenset[str] = frozenset()  # relations the workflow declares (DEF-07)


@dataclass(frozen=True)
class ChildRef:
    id: str
    workflow: str
    state: str
    outcome: str | None = None
    is_terminal: bool = False


@dataclass(frozen=True)
class Aggregate:
    """Counts for join rules (all, any, N of M, headcount). Joins should read
    outcomes, never state names (PAR-07)."""

    total: int
    by_state: Mapping[str, int]
    by_outcome: Mapping[str, int]
    terminal: int

    @property
    def active(self) -> int:
        return self.total - self.terminal

    def outcome_count(self, outcome: str) -> int:
        return self.by_outcome.get(outcome, 0)


@dataclass(frozen=True)
class Effect:
    """An external side effect, recorded now and delivered after commit."""

    kind: str
    payload: Mapping[str, Any]
    key: str


class HandleBackend(Protocol):
    """What the engine must provide. The real one is database-backed and runs
    inside the instance transaction; udf.testing has an in-memory one."""

    def create_child(
        self, parent_id: str, relation: str, ctx: dict[str, Any], start_state: str | None
    ) -> ChildRef: ...

    def children(self, parent_id: str, relation: str) -> list[ChildRef]: ...

    def fire_child(
        self, parent_id: str, child_id: str, action: str, actor: str, roles: frozenset[str]
    ) -> ChildRef: ...

    def cancel_children(
        self, parent_id: str, relation: str, action: str, actor: str, roles: frozenset[str]
    ) -> list[ChildRef]: ...

    def aggregate(self, parent_id: str, relation: str) -> Aggregate: ...


def _json_copy(value: Any, label: str, udf: str) -> Any:
    """Deep copy through JSON: proves the value is serialisable and breaks aliasing."""
    try:
        return json.loads(json.dumps(value))
    except (TypeError, ValueError) as exc:
        raise UdfContractError(
            f"{label} is not JSON serialisable: {exc}", udf=udf
        ) from exc


class EngineHandle:
    """The narrow handle given to every UDF.

    Public surface (and nothing else):
        actor, roles
        create_child, children, fire_child, aggregate
        idempotency_key, enqueue_effect
    """

    __slots__ = ("_call", "_backend", "_effects", "_closed")

    def __init__(self, call: UdfCall, backend: HandleBackend) -> None:
        self._call = call
        self._backend = backend
        self._effects: list[Effect] = []
        self._closed = False

    # ------------------------------------------------------------ who is acting
    @property
    def actor(self) -> str:
        return self._call.actor

    @property
    def roles(self) -> frozenset[str]:
        return self._call.roles

    # ------------------------------------------------------------ children
    def create_child(
        self,
        relation: str,
        ctx: Mapping[str, Any] | None = None,
        *,
        start_state: str | None = None,
    ) -> ChildRef:
        self._ready(relation)
        child_ctx = _json_copy(dict(ctx or {}), "child ctx", self._call.udf_name)
        return self._backend.create_child(
            self._call.instance_id, relation, child_ctx, start_state
        )

    def children(self, relation: str) -> list[ChildRef]:
        self._ready(relation)
        return self._backend.children(self._call.instance_id, relation)

    def fire_child(self, child_id: str, action: str) -> ChildRef:
        """Fire a manual action on a child, as the current actor with their roles."""
        self._ready()
        return self._backend.fire_child(
            self._call.instance_id, child_id, action, self._call.actor, self._call.roles
        )

    def cancel_children(self, relation: str, action: str = "cancel") -> list[ChildRef]:
        """PAR-09: cancel every live child filling `relation`, then let the parent end.

        A parent cannot enter a terminal state while a child is running. This is
        the explicit way out: fire `action` on each non-terminal child (skipping
        the ones that already finished) inside the same transition, so by the time
        the parent's move is committed there are no live children left.

        All or nothing: if a child refuses the action, the exception propagates and
        the whole transition rolls back, including the parent's move.
        """
        self._ready(relation)
        return self._backend.cancel_children(
            self._call.instance_id, relation, action, self._call.actor, self._call.roles
        )

    def aggregate(self, relation: str) -> Aggregate:
        self._ready(relation)
        return self._backend.aggregate(self._call.instance_id, relation)

    # ------------------------------------------------------------ UDF-10
    def idempotency_key(self, purpose: str = "") -> str:
        """A key that is the same on every retry of this transition attempt and
        different for every new entry into the state. Send it to external
        systems so a repeated call is harmless."""
        c = self._call
        raw = "\x1f".join(
            [c.instance_id, c.workflow, str(c.workflow_version), c.from_state,
             c.state_entry, c.udf_name, purpose]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def enqueue_effect(
        self, kind: str, payload: Mapping[str, Any], *, key: str | None = None
    ) -> str:
        """Record an external side effect for delivery after commit (outbox).
        The same effect enqueued twice in one run is kept once. Returns the key."""
        self._ready()
        if not isinstance(kind, str) or not kind:
            raise UdfContractError("effect kind must be a non-empty string", udf=self._call.udf_name)
        body = _json_copy(dict(payload), "effect payload", self._call.udf_name)
        if key is None:
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()[:16]
            key = self.idempotency_key(f"{kind}:{digest}")
        if all(e.key != key for e in self._effects):
            self._effects.append(Effect(kind=kind, payload=body, key=key))
        return key

    # ------------------------------------------------------------ internals
    def _ready(self, relation: str | None = None) -> None:
        if self._closed:
            raise UdfContractError(
                "the engine handle can only be used while the UDF is running",
                udf=self._call.udf_name,
            )
        if relation is not None and relation not in self._call.relations:
            raise UndeclaredRelationError(
                f"relation '{relation}' is not declared by workflow "
                f"'{self._call.workflow}'",
                udf=self._call.udf_name,
            )

    def _close(self) -> None:
        self._closed = True
