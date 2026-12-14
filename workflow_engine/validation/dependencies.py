"""Dependency, trigger, and timer checks per tasks.md VAL rules."""

from __future__ import annotations

import re
from datetime import timedelta

from workflow_engine.schema.json_serializer import WorkflowDefinition
from workflow_engine.validation.issues import (
    INCONSISTENT_TRIGGER_FIELDS,
    INVALID_TIMER_DURATION,
    MISSING_ALLOWED_ROLES,
    UNDECLARED_RELATION,
    Issue,
)


# ---------------------------------------------------------------- VAL-11
def check_manual_transition_roles(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-11: Manual transitions must have a non-empty allowedRoles."""
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if move.trigger == "manual":
            if not move.allowed_roles:
                issues.append(
                    Issue(
                        "error",
                        MISSING_ALLOWED_ROLES,
                        f"transitions[{ti}].allowedRoles",
                        f"manual transition '{move.action or ti}' must have a non-empty allowedRoles.",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-12
def check_trigger_consistency(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-12: Trigger fields are consistent:
    - manual: needs action, requires allowed_roles, forbids after and relation.
    - timer: needs after, forbids action, relation, and allowed_roles.
    - child-event: needs relation, forbids action, after, and allowed_roles.
    """
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if move.trigger == "manual":
            if not move.action:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].action",
                        f"manual transition requires an 'action'.",
                    )
                )
            if move.after is not None:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].after",
                        f"manual transition '{move.action or ti}' must not specify 'after'.",
                    )
                )
            if move.relation is not None:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].relation",
                        f"manual transition '{move.action or ti}' must not specify 'relation'.",
                    )
                )
        elif move.trigger == "timer":
            if not move.after:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].after",
                        f"timer transition requires 'after'.",
                    )
                )
            if move.action is not None:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].action",
                        f"timer transition must not specify 'action'.",
                    )
                )
            if move.relation is not None:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].relation",
                        f"timer transition must not specify 'relation'.",
                    )
                )
            if move.allowed_roles:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].allowedRoles",
                        f"timer transition must not specify 'allowedRoles'.",
                    )
                )
        elif move.trigger == "child-event":
            if not move.relation:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].relation",
                        f"child-event transition requires 'relation'.",
                    )
                )
            if move.action is not None:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].action",
                        f"child-event transition must not specify 'action'.",
                    )
                )
            if move.after is not None:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].after",
                        f"child-event transition must not specify 'after'.",
                    )
                )
            if move.allowed_roles:
                issues.append(
                    Issue(
                        "error",
                        INCONSISTENT_TRIGGER_FIELDS,
                        f"transitions[{ti}].allowedRoles",
                        f"child-event transition must not specify 'allowedRoles'.",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-13
WEEK_REGEX = re.compile(r"^P(?P<weeks>\d+(?:\.\d+)?)W$")

STANDARD_REGEX = re.compile(
    r"^P"
    r"(?:(?P<years>\d+(?:\.\d+)?)Y)?"
    r"(?:(?P<months>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T"
    r"(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?"
    r")?$"
)


#: VAL-13: the longest timer this engine will accept.
#:
#: A duration must be *usable*, not merely well-formed: `P9999Y` is legal ISO-8601
#: but adding it to a date overflows `datetime`, so it must be refused at publish
#: time rather than arming a timer that can never fire. 10 years is far beyond any
#: real timeout (the longest example workflow uses P90D) and leaves two orders of
#: magnitude of headroom below the datetime ceiling.
MAX_TIMER_DURATION = timedelta(days=365 * 10)


def _duration_length(value: str) -> timedelta | None:
    """Parse with the engine's own parser so validation and arming agree."""
    from workflow_engine.instances.durations import DurationError, parse_duration

    try:
        return parse_duration(value)
    except (DurationError, OverflowError):
        return None


def is_valid_positive_iso8601_duration(value: str) -> bool:
    if not isinstance(value, str):
        return False
    val = value.strip()
    if not val or val in ("P", "PT") or val.endswith("T"):
        return False

    # Week-only format (PnW)
    week_match = WEEK_REGEX.match(val)
    if week_match:
        try:
            return float(week_match.group("weeks")) > 0
        except ValueError:
            return False

    # Standard format
    match = STANDARD_REGEX.match(val)
    if not match:
        return False

    if "T" in val:
        time_part = val.split("T", 1)[1]
        if not time_part or not any(c in time_part for c in ("H", "M", "S")):
            return False

    groups = match.groupdict()
    found = False
    total = 0.0
    for v in groups.values():
        if v is not None:
            found = True
            try:
                total += float(v)
            except ValueError:
                return False

    if not found or total <= 0:
        return False

    # VAL-13: reject a duration too long to arm without overflowing a datetime.
    length = _duration_length(val)
    if length is None or length > MAX_TIMER_DURATION:
        return False
    return True


def check_timer_durations(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-13: Timer durations must be valid positive ISO 8601."""
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if move.after is not None:
            if not is_valid_positive_iso8601_duration(move.after):
                issues.append(
                    Issue(
                        "error",
                        INVALID_TIMER_DURATION,
                        f"transitions[{ti}].after",
                        f"transition has invalid timer duration '{move.after}'; "
                        f"must be a positive ISO 8601 duration (e.g. 'PT1H', 'P1D').",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-14 (part 1)
def check_relations_declared(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-14: child-event transition relation must be declared in defn.relations."""
    issues = []
    declared = set(defn.relations.keys()) if defn.relations else set()
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if move.trigger == "child-event" and move.relation:
            if move.relation not in declared:
                issues.append(
                    Issue(
                        "error",
                        UNDECLARED_RELATION,
                        f"transitions[{ti}].relation",
                        f"child-event transition references undeclared relation '{move.relation}'.",
                    )
                )
    return issues
