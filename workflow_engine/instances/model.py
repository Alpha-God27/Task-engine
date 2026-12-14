"""The vocabulary of workflow instances (INS-03, INS-07, TIM-10).

An Instance is a frozen record: once the store hands one out, changing your copy
can never change what is stored. Reading one is completely safe to share.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

from workflow_engine.instances.errors import (
    CtxNotSerializable,
    CtxTooLarge,
    InvalidContext,
    InvalidInstance,
    InvalidRelation,
)

NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")

#: INS-07: how large an instance's ctx may be, measured as canonical JSON in UTF-8.
DEFAULT_MAX_CTX_BYTES = 64 * 1024


# --------------------------------------------------------------------------
# small checks shared by every record
# --------------------------------------------------------------------------
def check_instance_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInstance(f"instance id must be a non-empty string, got {value!r}")
    return value


def check_workflow_name(value: object) -> str:
    if not isinstance(value, str) or not NAME_PATTERN.fullmatch(value):
        raise InvalidInstance(
            "workflow name must start with a letter and use only letters, digits, "
            f"'_' or '-', got {value!r}"
        )
    return value


def check_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidInstance(f"workflow version must be an integer of 1 or more, got {value!r}")
    return value


def check_state(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidInstance(f"state must be a non-empty string, got {value!r}")
    return value


def check_aware(value: object, label: str) -> datetime:
    """TIM-10: every stored time is timezone-aware (the service supplies UTC)."""
    if not isinstance(value, datetime):
        raise InvalidInstance(f"{label} must be a datetime, got {value!r}")
    if value.utcoffset() is None:
        raise InvalidInstance(f"{label} must be timezone-aware (TIM-10 stores UTC)")
    return value


def check_parent_relation(parent_id: str | None, relation: str | None) -> None:
    """INS-01: a child has BOTH a parent and a relation, or neither."""
    if (parent_id is None) != (relation is None):
        raise InvalidRelation(
            "a child must give both parent_id and relation; a root instance gives neither"
        )
    if parent_id is not None:
        check_instance_id(parent_id)
        if not isinstance(relation, str) or not relation:
            raise InvalidRelation("relation must be a non-empty string")


#: SEC-06: what a run id may look like. Permissive enough for a UUID, a batch
#: number or a tenant slug, strict enough to stay readable in a report.
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def check_run_id(value: object) -> str:
    if not isinstance(value, str) or not RUN_ID_PATTERN.fullmatch(value):
        raise InvalidInstance(
            "run_id must start with a letter or digit and use only letters, digits, "
            f"'_', '.', ':' or '-', at most 128 characters, got {value!r}"
        )
    return value


def check_entry_seq(value: object) -> int:
    """TIM-07: how many times this instance has entered a state.

    A counter, not a timestamp, is what makes two visits to the same state
    distinguishable: two moves inside one microsecond produce the same instant
    but never the same sequence number.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidInstance(f"entry_seq must be a non-negative integer, got {value!r}")
    return value


# --------------------------------------------------------------------------
# INS-07: ctx
# --------------------------------------------------------------------------
def freeze(value: Any) -> Any:
    """Read-only deep copy: mappings become read-only, lists become tuples.

    This is the in-memory representation. Convert back with thaw() and you get
    plain dicts and lists again, which is what canonical JSON needs.
    """
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    return value


def thaw(value: Any) -> Any:
    """Editable deep copy of anything freeze() produced (or any JSON-like value)."""
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value


def normalize_ctx(
    value: Mapping[str, Any] | None, *, max_bytes: int = DEFAULT_MAX_CTX_BYTES
) -> Mapping[str, Any]:
    """INS-07: ctx must be a JSON object, serialisable, and within the size limit.

    Returns a frozen deep copy, so the caller's dict is never kept by reference.
    """
    if value is None:
        return freeze({})
    if not isinstance(value, Mapping):
        raise InvalidContext(f"ctx must be a JSON object (mapping), got {type(value).__name__}")
    try:
        encoded = json.dumps(thaw(value), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise CtxNotSerializable(f"ctx is not JSON serialisable: {exc}") from exc
    size = len(encoded.encode("utf-8"))
    if size > max_bytes:
        raise CtxTooLarge(f"ctx is {size} bytes; the limit is {max_bytes} bytes")
    return freeze(json.loads(encoded))


# --------------------------------------------------------------------------
# INS-03: the stored instance
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Instance:
    """One running workflow instance, pinned to the definition version it started on.

    id                engine-assigned identity
    workflow          definition name
    workflow_version  exact version this instance is pinned to (VER-06)
    state             current state name
    ctx               the instance's data, stored as JSON (INS-07)
    parent_id         parent instance id, or None for a root (INS-01)
    relation          the relation this child fills on its parent, or None
    state_entered_at  when the current state was entered (TIM-01 anchors timers here)
    created_at        when the instance was created
    updated_at        when the instance last changed
    """

    id: str
    workflow: str
    workflow_version: int
    state: str
    ctx: Mapping[str, Any] = field(default_factory=lambda: freeze({}))
    parent_id: str | None = None
    relation: str | None = None
    state_entered_at: datetime = None  # type: ignore[assignment]
    created_at: datetime = None  # type: ignore[assignment]
    updated_at: datetime = None  # type: ignore[assignment]
    #: SEC-06: the run (or tenant, or batch) this instance belongs to. Every row
    #: the engine writes carries it, so two runs of the same workflow never blend
    #: into one pile: list_instances(run_id=...) and get_history(...) can be scoped
    #: to exactly one run. It is durable identity, not ctx, so retention redaction
    #: cannot erase it.
    run_id: str | None = None
    #: TIM-07: incremented on EVERY entry into a state (including a self loop).
    #: It is the unambiguous half of the staleness token: `state_entered_at` can
    #: repeat within one microsecond (or under an injected clock), a counter
    #: cannot. Zero means "never entered / legacy row".
    entry_seq: int = 0
    #: PER-02: a finished instance is FLAGGED, never deleted. These three are set
    #: when the instance reaches an end state, and are how "done" is recorded
    #: independently of the definition's state names.
    completed: bool = False
    completed_at: datetime | None = None
    completion_reason: str | None = None

    def __post_init__(self) -> None:
        check_instance_id(self.id)
        check_workflow_name(self.workflow)
        check_version(self.workflow_version)
        check_state(self.state)
        if not isinstance(self.ctx, Mapping):
            raise InvalidContext(f"ctx must be a JSON object (mapping), got {type(self.ctx).__name__}")
        object.__setattr__(self, "ctx", freeze(self.ctx))
        check_parent_relation(self.parent_id, self.relation)
        check_aware(self.state_entered_at, "state_entered_at")
        check_aware(self.created_at, "created_at")
        check_aware(self.updated_at, "updated_at")
        if self.run_id is not None:
            check_run_id(self.run_id)
        check_entry_seq(self.entry_seq)
        if self.completed_at is not None:
            check_aware(self.completed_at, "completed_at")
        if self.completed and self.completed_at is None:
            raise InvalidInstance("a completed instance must record completed_at")

    @property
    def is_root(self) -> bool:
        return self.parent_id is None


# --------------------------------------------------------------------------
# PER-02: one append-only history row
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class HistoryEntry:
    """PER-02: an append-only record of one state change.

    from_state is None for the row written when the instance is created.

    inputs is the caller-supplied data that drove the action, recorded so the
    audit trail can explain WHY a move happened, not only that it did. It is
    audit metadata: the UDF still reads and writes ctx, never inputs.
    """

    instance_id: str
    from_state: str | None
    to_state: str
    trigger: str
    actor: str
    ctx: Mapping[str, Any]
    at: datetime
    action: str | None = None
    udf: str | None = None
    idempotency_key: str | None = None
    inputs: Mapping[str, Any] | None = None
    #: SEC-06: the run this row belongs to, copied from the instance. Lets a
    #: report read one run's history without joining to workflow_instance, and
    #: survives PER-07 redaction because it is identity, not payload.
    run_id: str | None = None
    #: PER-07: True once the ctx snapshot has been aged out. The row, its
    #: from/to/action/actor survive; only the payload is gone.
    redacted: bool = False

    def __post_init__(self) -> None:
        check_instance_id(self.instance_id)
        if self.from_state is not None:
            check_state(self.from_state)
        check_state(self.to_state)
        if not isinstance(self.trigger, str) or not self.trigger:
            raise InvalidInstance("trigger must be a non-empty string")
        if not isinstance(self.actor, str) or not self.actor:
            raise InvalidInstance("actor must be a non-empty string")
        if not isinstance(self.ctx, Mapping):
            raise InvalidContext(f"ctx must be a JSON object (mapping), got {type(self.ctx).__name__}")
        object.__setattr__(self, "ctx", freeze(self.ctx))
        if self.inputs is not None:
            if not isinstance(self.inputs, Mapping):
                raise InvalidContext(
                    f"inputs must be a JSON object (mapping), got {type(self.inputs).__name__}"
                )
            object.__setattr__(self, "inputs", freeze(self.inputs))
        if self.run_id is not None:
            check_run_id(self.run_id)
        check_aware(self.at, "at")
