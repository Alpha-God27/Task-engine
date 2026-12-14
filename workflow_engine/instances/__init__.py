"""Workflow instances, manual transitions, parents and timers
(tasks.md sections 5, 6, 7 and 8).

Create and read instances, fire manual transitions through a UDF, keep parents
in step with their children, and run durable timers. Storage is always a port:
InstanceStore and TimerStore have in-memory reference adapters, and
instances.contract.InstanceStoreContract proves any other adapter conforms.
"""

from workflow_engine.instances.children import (
    EngineBackend,
    Transfer,
    aggregate_of,
    all_outcome,
    any_outcome,
    child_ref,
    count_outcome,
    transfer_child,
)
from workflow_engine.instances.durations import DurationError, parse_duration
from workflow_engine.instances.errors import (
    ConcurrencyConflict,
    CtxNotSerializable,
    CtxTooLarge,
    DefinitionVersionMissing,
    DuplicateInstance,
    InstanceError,
    InstanceNotFound,
    InvalidContext,
    InvalidInstance,
    InvalidRelation,
    InvalidStartState,
    NotAuthorized,
    ParentHasLiveChildren,
    ParentNotActive,
    ParentNotFound,
    TerminalInstanceState,
    TransitionError,
    TransitionNotAllowed,
)
from workflow_engine.instances.memory import InMemoryInstanceStore
from workflow_engine.instances.model import (
    DEFAULT_MAX_CTX_BYTES,
    HistoryEntry,
    Instance,
    freeze,
    normalize_ctx,
    thaw,
)
from workflow_engine.instances.parents import (
    ParentFiring,
    ParentOutcome,
    child_event_transitions,
    fire_parent_transitions,
)
from workflow_engine.instances.roles import is_allowed, normalize_roles
from workflow_engine.instances.scheduler import Scheduler, SchedulerReport, TimerFiring
from workflow_engine.instances.service import Created, DefinitionResolver, InstanceService
from workflow_engine.instances.store import (
    EffectRecord,
    FailedAttempt,
    InstanceFilter,
    InstanceStore,
    InstanceTransaction,
    Page,
)
from workflow_engine.instances.timer_memory import InMemoryTimerStore
from workflow_engine.instances.timer_rules import (
    arm_timers,
    backoff_delay,
    cancel_timers,
    is_stale,
    rearm_after_transition,
    state_entry_token,
    timer_transitions,
    timers_for_state,
)
from workflow_engine.instances.timers import Timer, TimerStatus, TimerStore
from workflow_engine.instances.transitions import (
    AvailableAction,
    FireResult,
    Transition,
    TransitionService,
    actions_from,
    manual_transitions,
    transition_for,
)

__all__ = [
    "AvailableAction",
    "ConcurrencyConflict",
    "Created",
    "CtxNotSerializable",
    "CtxTooLarge",
    "DEFAULT_MAX_CTX_BYTES",
    "DefinitionResolver",
    "DefinitionVersionMissing",
    "DuplicateInstance",
    "DurationError",
    "EffectRecord",
    "EngineBackend",
    "FailedAttempt",
    "FireResult",
    "HistoryEntry",
    "InMemoryInstanceStore",
    "InMemoryTimerStore",
    "Instance",
    "InstanceError",
    "InstanceFilter",
    "InstanceNotFound",
    "InstanceService",
    "InstanceStore",
    "InstanceTransaction",
    "InvalidContext",
    "InvalidInstance",
    "InvalidRelation",
    "InvalidStartState",
    "NotAuthorized",
    "Page",
    "ParentFiring",
    "ParentHasLiveChildren",
    "ParentNotActive",
    "ParentNotFound",
    "ParentOutcome",
    "Scheduler",
    "SchedulerReport",
    "TerminalInstanceState",
    "Timer",
    "TimerFiring",
    "TimerStatus",
    "TimerStore",
    "Transfer",
    "Transition",
    "TransitionError",
    "TransitionNotAllowed",
    "TransitionService",
    "actions_from",
    "aggregate_of",
    "all_outcome",
    "any_outcome",
    "arm_timers",
    "backoff_delay",
    "cancel_timers",
    "child_event_transitions",
    "child_ref",
    "count_outcome",
    "fire_parent_transitions",
    "freeze",
    "is_allowed",
    "is_stale",
    "manual_transitions",
    "normalize_ctx",
    "normalize_roles",
    "parse_duration",
    "rearm_after_transition",
    "state_entry_token",
    "thaw",
    "timer_transitions",
    "timers_for_state",
    "transfer_child",
    "transition_for",
]
