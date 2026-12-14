"""An in-memory HandleBackend, so UDFs can be unit tested with no database."""

from __future__ import annotations

from collections import Counter
from typing import Any

from workflow_engine.udf.errors import ChildNotFoundError
from workflow_engine.udf.handle import Aggregate, ChildRef


class InMemoryBackend:
    def __init__(self, relation_workflows: dict[str, str] | None = None) -> None:
        self.relation_workflows = relation_workflows or {}
        self._children: dict[tuple[str, str], list[ChildRef]] = {}
        self._counter = 0
        self.created: list[tuple[str, str, dict[str, Any], str | None]] = []
        self.fired: list[tuple[str, str, str, frozenset[str]]] = []  # child, action, actor, roles
        self.scripted: dict[tuple[str, str], ChildRef] = {}  # (child_id, action) -> new state

    def add_child(
        self, parent_id: str, relation: str, *, id: str, state: str = "Start",
        outcome: str | None = None, is_terminal: bool = False, workflow: str | None = None,
    ) -> ChildRef:
        ref = ChildRef(id, workflow or self.relation_workflows.get(relation, relation),
                       state, outcome, is_terminal)
        self._children.setdefault((parent_id, relation), []).append(ref)
        return ref

    def create_child(self, parent_id, relation, ctx, start_state):
        self._counter += 1
        self.created.append((parent_id, relation, ctx, start_state))
        return self.add_child(parent_id, relation, id=f"child-{self._counter}",
                              state=start_state or "Start")

    def children(self, parent_id, relation):
        return list(self._children.get((parent_id, relation), []))

    def fire_child(self, parent_id, child_id, action, actor, roles):
        for (pid, relation), kids in self._children.items():
            if pid != parent_id:
                continue
            for i, kid in enumerate(kids):
                if kid.id == child_id:
                    self.fired.append((child_id, action, actor, roles))
                    kids[i] = self.scripted.get((child_id, action), kid)
                    return kids[i]
        raise ChildNotFoundError(child_id)

    def cancel_children(self, parent_id, relation, action, actor, roles):
        """PAR-09: fire `action` on each non-terminal child of this relation."""
        out = []
        for kid in list(self._children.get((parent_id, relation), [])):
            if kid.is_terminal:
                continue
            out.append(self.fire_child(parent_id, kid.id, action, actor, roles))
        return out

    def aggregate(self, parent_id, relation):
        kids = self.children(parent_id, relation)
        return Aggregate(
            total=len(kids),
            by_state=dict(Counter(k.state for k in kids)),
            by_outcome=dict(Counter(k.outcome for k in kids if k.outcome is not None)),
            terminal=sum(1 for k in kids if k.is_terminal),
        )
