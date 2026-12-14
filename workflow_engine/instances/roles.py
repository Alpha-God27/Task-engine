"""TRN-02 / SEC-02: role checks.

Roles are plain strings scoped to a workflow definition. The caller supplies
them (SEC-01); the engine owns no users. A transition is permitted when the
actor's roles intersect the transition's allowedRoles.
"""

from __future__ import annotations

from collections.abc import Iterable


def normalize_roles(roles: str | Iterable[str] | None) -> frozenset[str]:
    """Turn whatever a caller passed into a frozenset of role names.

    A single string is one role, not an iterable of characters, because
    ``fire(..., roles="reviewer")`` is the obvious thing to write.
    """
    if roles is None:
        return frozenset()
    if isinstance(roles, str):
        return frozenset({roles})
    return frozenset(str(r) for r in roles)


def is_allowed(required: Iterable[str], held: Iterable[str]) -> bool:
    """TRN-02: permitted when the two sets intersect.

    An empty ``required`` allows nobody. Publishing rejects such transitions
    (VAL-11), so this only guards a hand-built definition.
    """
    return bool(set(required) & set(held))
