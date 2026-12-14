"""VER-10: what changed between two versions of a definition.

Works on the raw JSON bodies, so it does not depend on your model classes. Key
names are compared ignoring case and underscores, so `allowedRoles` and
`allowed_roles` are the same field and a pure re-spelling is not a change.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from workflow_engine.versioning.model import thaw

_IGNORED_TOP_LEVEL = {"id", "name", "version", "states", "transitions", "relations", "$schema"}
_SET_LIKE = {"targets", "allowedroles"}  # order does not matter in these lists


@dataclass(frozen=True)
class FieldChange:
    field: str
    old: Any
    new: Any


@dataclass(frozen=True)
class ItemChange:
    key: str
    changes: tuple[FieldChange, ...]


@dataclass(frozen=True)
class DefinitionDiff:
    old_version: int | None
    new_version: int | None
    states_added: tuple[str, ...] = ()
    states_removed: tuple[str, ...] = ()
    states_changed: tuple[ItemChange, ...] = ()
    transitions_added: tuple[str, ...] = ()
    transitions_removed: tuple[str, ...] = ()
    transitions_changed: tuple[ItemChange, ...] = ()
    relations_added: tuple[str, ...] = ()
    relations_removed: tuple[str, ...] = ()
    relations_changed: tuple[FieldChange, ...] = ()
    other_changes: tuple[FieldChange, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not any((self.states_added, self.states_removed, self.states_changed,
                        self.transitions_added, self.transitions_removed, self.transitions_changed,
                        self.relations_added, self.relations_removed, self.relations_changed,
                        self.other_changes))

    def summary(self) -> str:
        if self.is_empty:
            return f"v{self.old_version} -> v{self.new_version}: no changes"
        lines = [f"v{self.old_version} -> v{self.new_version}"]
        for label, items in (("state added", self.states_added), ("state removed", self.states_removed),
                             ("transition added", self.transitions_added),
                             ("transition removed", self.transitions_removed),
                             ("relation added", self.relations_added),
                             ("relation removed", self.relations_removed)):
            lines += [f"  + {label}: {i}" if "added" in label else f"  - {label}: {i}" for i in items]
        for label, changes in (("state changed", self.states_changed), ("transition changed", self.transitions_changed)):
            for item in changes:
                lines.append(f"  ~ {label}: {item.key}")
                lines += [f"      {c.field}: {c.old!r} -> {c.new!r}" for c in item.changes]
        lines += [f"  ~ relation {c.field}: {c.old!r} -> {c.new!r}" for c in self.relations_changed]
        lines += [f"  ~ {c.field}: {c.old!r} -> {c.new!r}" for c in self.other_changes]
        return "\n".join(lines)


# ------------------------------------------------------------------ helpers
def _norm(key: str) -> str:
    return key.replace("_", "").lower()


def _items(obj: Mapping[str, Any]) -> dict[str, tuple[str, Any]]:
    """normalised key -> (original key, plain value)"""
    return {_norm(k): (k, thaw(v)) for k, v in obj.items()}


def _comparable(norm_key: str, value: Any) -> Any:
    if norm_key in _SET_LIKE and isinstance(value, list) and all(isinstance(v, str) for v in value):
        return sorted(value)
    return value


def _field_changes(old: Mapping[str, Any], new: Mapping[str, Any], skip: set[str]) -> tuple[FieldChange, ...]:
    a, b = _items(old), _items(new)
    changes = []
    for nk in sorted((a.keys() | b.keys()) - skip):
        old_val = a[nk][1] if nk in a else None
        new_val = b[nk][1] if nk in b else None
        if _comparable(nk, old_val) != _comparable(nk, new_val):
            changes.append(FieldChange((b.get(nk) or a[nk])[0], old_val, new_val))
    return tuple(changes)


def _transition_key(source: str | None, t: Mapping[str, Any], index: int) -> str:
    n = {_norm(k): v for k, v in t.items()}
    trigger = n.get("trigger")
    if trigger == "manual":
        label = f"manual:{n.get('action')}"
    elif trigger == "timer":
        label = "timer"
    elif trigger == "child-event":
        label = f"child-event:{n.get('relation')}"
    elif "name" in n:
        label = str(n["name"])
    else:
        targets = n.get("targets") or []
        label = "->" + ",".join(map(str, targets)) if targets else f"#{index}"
    return f"{source} [{label}]"


def _expand_transitions(transitions: Any) -> dict[str, Mapping[str, Any]]:
    """One entry per source state, so `from: [A, B]` is two transitions (DEF-06)."""
    out: dict[str, Mapping[str, Any]] = {}
    for index, raw in enumerate(transitions or []):
        t = thaw(raw)
        from_key = next((k for k in t if _norm(k) == "from"), None)
        sources = t.get(from_key) if from_key else None
        sources = [sources] if isinstance(sources, str) or sources is None else list(sources)
        rest = {k: v for k, v in t.items() if k != from_key}
        for source in sources:
            key = base = _transition_key(source, rest, index)
            n = 2
            while key in out:
                key = f"{base}#{n}"
                n += 1
            out[key] = rest
    return out


def _relations(value: Any) -> dict[str, Any]:
    value = thaw(value)
    if isinstance(value, Mapping):
        return dict(value)
    return {str(v): None for v in (value or [])}


def _version(body: Mapping[str, Any]) -> int | None:
    v = body.get("version")
    return v if isinstance(v, int) and not isinstance(v, bool) else None


# ------------------------------------------------------------------ the diff
def diff_definitions(old: Mapping[str, Any], new: Mapping[str, Any]) -> DefinitionDiff:
    old_states = {s["name"]: s for s in thaw(old.get("states", []))}
    new_states = {s["name"]: s for s in thaw(new.get("states", []))}
    states_changed = tuple(
        ItemChange(name, ch)
        for name in sorted(old_states.keys() & new_states.keys())
        if (ch := _field_changes(old_states[name], new_states[name], {"name"}))
    )

    old_t, new_t = _expand_transitions(old.get("transitions")), _expand_transitions(new.get("transitions"))
    transitions_changed = tuple(
        ItemChange(key, ch)
        for key in sorted(old_t.keys() & new_t.keys())
        if (ch := _field_changes(old_t[key], new_t[key], set()))
    )

    old_r, new_r = _relations(old.get("relations")), _relations(new.get("relations"))
    relations_changed = tuple(
        FieldChange(name, old_r[name], new_r[name])
        for name in sorted(old_r.keys() & new_r.keys()) if old_r[name] != new_r[name]
    )

    skip = {_norm(k) for k in _IGNORED_TOP_LEVEL}
    other = tuple(
        FieldChange(c.field, c.old, c.new)
        for c in _field_changes({k: v for k, v in old.items() if _norm(k) not in skip},
                                {k: v for k, v in new.items() if _norm(k) not in skip}, set())
    )

    return DefinitionDiff(
        old_version=_version(old), new_version=_version(new),
        states_added=tuple(sorted(new_states.keys() - old_states.keys())),
        states_removed=tuple(sorted(old_states.keys() - new_states.keys())),
        states_changed=states_changed,
        transitions_added=tuple(sorted(new_t.keys() - old_t.keys())),
        transitions_removed=tuple(sorted(old_t.keys() - new_t.keys())),
        transitions_changed=transitions_changed,
        relations_added=tuple(sorted(new_r.keys() - old_r.keys())),
        relations_removed=tuple(sorted(old_r.keys() - new_r.keys())),
        relations_changed=relations_changed,
        other_changes=other,
    )
