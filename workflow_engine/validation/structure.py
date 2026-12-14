"""Structure checks: state and graph topology of ONE workflow per tasks.md VAL rules."""

from collections import deque
from difflib import get_close_matches

from workflow_engine.schema.json_serializer import WorkflowDefinition
from workflow_engine.validation.issues import (
    DEAD_END_STATE,
    DUPLICATE_ACTION_FOR_STATE,
    DUPLICATE_STATE_NAME,
    DUPLICATE_TARGETS,
    EMPTY_TARGETS,
    END_STATE_HAS_TRANSITIONS,
    END_STATE_WITHOUT_OUTCOME,
    HUMAN_WAIT_WITHOUT_TIMER,
    NO_END_STATE,
    NO_START_STATE,
    OUTCOME_ON_NON_END_STATE,
    TRAP_STATE,
    UNKNOWN_FROM_STATE,
    UNKNOWN_TARGET_STATE,
    UNREACHABLE_STATE,
    Issue,
)


def _did_you_mean(name: str, known: list[str]) -> str:
    close = get_close_matches(name, known, n=1)
    return f" Did you mean '{close[0]}'?" if close else ""


# ---------------------------------------------------------------- VAL-01
def check_has_start_state(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-01: At least one start state."""
    if any(s.is_start_state for s in defn.states):
        return []
    return [
        Issue(
            "error",
            NO_START_STATE,
            "states",
            "workflow has no start state (at least one state must have is_start_state: true).",
        )
    ]


# ---------------------------------------------------------------- VAL-02
def check_has_end_state(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-02: At least one end state."""
    if any(s.is_end_state for s in defn.states):
        return []
    return [
        Issue(
            "error",
            NO_END_STATE,
            "states",
            "workflow has no end state (at least one state must have is_end_state: true).",
        )
    ]


# ---------------------------------------------------------------- VAL-03
def check_state_names_unique(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-03: State names unique."""
    seen: set[str] = set()
    issues: list[Issue] = []
    for si, s in enumerate(defn.states):
        if s.name in seen:
            issues.append(
                Issue(
                    "error",
                    DUPLICATE_STATE_NAME,
                    f"states[{si}].name",
                    f"duplicate state name '{s.name}' detected.",
                )
            )
        seen.add(s.name)
    return issues


# ---------------------------------------------------------------- VAL-04 (from)
def check_from_states_exist(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-04: Every from entry refers to an existing state."""
    known = [s.name for s in defn.states]
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        for fi, name in enumerate(move.from_states):
            if name not in known:
                issues.append(
                    Issue(
                        "error",
                        UNKNOWN_FROM_STATE,
                        f"transitions[{ti}].from[{fi}]" if len(move.from_states) > 1 else f"transitions[{ti}].from",
                        f"transition starts from '{name}', which is not a state in this workflow.{_did_you_mean(name, known)}",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-04 & VAL-05 (targets)
def check_to_states_exist(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-04: Every targets entry refers to an existing state. VAL-05: targets is non-empty."""
    known = [s.name for s in defn.states]
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if not move.targets:
            issues.append(
                Issue(
                    "error",
                    EMPTY_TARGETS,
                    f"transitions[{ti}].targets",
                    f"transition has no target states (targets must be non-empty).",
                )
            )
            continue

        for idx, target in enumerate(move.targets):
            if target not in known:
                issues.append(
                    Issue(
                        "error",
                        UNKNOWN_TARGET_STATE,
                        f"transitions[{ti}].targets[{idx}]",
                        f"transition targets '{target}', which is not a state in this workflow.{_did_you_mean(target, known)}",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-06
def check_action_names_unique_per_source_state(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-06: Action names unique per source state."""
    actions_by_state: dict[str, dict[str, int]] = {}
    issues: list[Issue] = []

    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if not move.action:
            continue
        for src in move.from_states:
            if src not in actions_by_state:
                actions_by_state[src] = {}
            if move.action in actions_by_state[src]:
                issues.append(
                    Issue(
                        "error",
                        DUPLICATE_ACTION_FOR_STATE,
                        f"transitions[{ti}].action",
                        f"state '{src}' has multiple transitions with action '{move.action}'.",
                    )
                )
            else:
                actions_by_state[src][move.action] = ti

    return issues


# ---------------------------------------------------------------- VAL-07
def check_no_moves_from_end_state(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-07: End states have no outgoing transitions."""
    finals = {s.name for s in defn.states if s.is_end_state}
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        for fi, name in enumerate(move.from_states):
            if name in finals:
                issues.append(
                    Issue(
                        "error",
                        END_STATE_HAS_TRANSITIONS,
                        f"transitions[{ti}].from[{fi}]" if len(move.from_states) > 1 else f"transitions[{ti}].from",
                        f"transition cannot leave end state '{name}'.",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-08
def check_states_reachable(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-08: Every state is reachable from a start state."""
    known = {s.name for s in defn.states}
    starts = [s.name for s in defn.states if s.is_start_state]
    if not starts:
        return []

    graph: dict[str, set[str]] = {name: set() for name in known}
    for move in defn.transitions:
        for target in move.targets:
            if target in known:
                for source in move.from_states:
                    if source in known:
                        graph[source].add(target)

    reached = set(starts)
    queue = deque(starts)
    while queue:
        current = queue.popleft()
        for nxt in graph[current]:
            if nxt not in reached:
                reached.add(nxt)
                queue.append(nxt)

    issues = []
    for si, state in enumerate(defn.states):
        if state.name in reached:
            continue
        issues.append(
            Issue(
                "error",
                UNREACHABLE_STATE,
                f"states[{si}]",
                f"state '{state.name}' cannot be reached from any start state ({', '.join(starts)}).",
            )
        )
    return issues


# ---------------------------------------------------------------- VAL-09
def check_no_dead_ends(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-09: Every non-terminal state must have an outgoing transition."""
    outgoing: set[str] = set()
    for move in defn.transitions:
        outgoing.update(move.from_states)

    issues = []
    for si, state in enumerate(defn.states):
        if state.is_end_state or state.name in outgoing:
            continue
        issues.append(
            Issue(
                "error",
                DEAD_END_STATE,
                f"states[{si}]",
                f"non-terminal state '{state.name}' has no outgoing transitions.",
            )
        )
    return issues


def check_no_trap_states(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-09: Every non-terminal state has a path to an end state (cycles must have an exit).

    Does not duplicate dead-end states (states with 0 outgoing moves).
    """
    known = {s.name for s in defn.states}
    finals = [s.name for s in defn.states if s.is_end_state]
    if not finals:
        return []

    outgoing: set[str] = set()
    rev_graph: dict[str, set[str]] = {name: set() for name in known}
    for move in defn.transitions:
        outgoing.update(move.from_states)
        for target in move.targets:
            if target in known:
                for source in move.from_states:
                    if source in known:
                        rev_graph[target].add(source)

    can_finish = set(finals)
    queue = deque(finals)
    while queue:
        current = queue.popleft()
        for prev in rev_graph[current]:
            if prev not in can_finish:
                can_finish.add(prev)
                queue.append(prev)

    issues = []
    for si, state in enumerate(defn.states):
        # Exclude states that can finish, and exclude dead-end states (already reported as DEAD_END_STATE)
        if state.name in can_finish or state.name not in outgoing:
            continue
        issues.append(
            Issue(
                "error",
                TRAP_STATE,
                f"states[{si}]",
                f"state '{state.name}' has outgoing transitions but cannot reach any end state (cycle without exit).",
            )
        )
    return issues


# ---------------------------------------------------------------- VAL-16
def check_outcome_only_on_end_states(defn: WorkflowDefinition) -> list[Issue]:
    """VAL-16: outcome allowed only on end states."""
    issues: list[Issue] = []
    for si, state in enumerate(defn.states):
        if state.outcome is not None and not state.is_end_state:
            issues.append(
                Issue(
                    "error",
                    OUTCOME_ON_NON_END_STATE,
                    f"states[{si}].outcome",
                    f"state '{state.name}' has outcome '{state.outcome}' but is not an end state.",
                )
            )
    return issues


# ---------------------------------------------------------------- VAL-17
def check_val17_warnings(
    defn: WorkflowDefinition, *, strict_lint: bool = False
) -> list[Issue]:
    """VAL-17: Warnings: end state without outcome, duplicate targets, and human wait without timer."""
    issues: list[Issue] = []

    # 1. End state without outcome
    for si, state in enumerate(defn.states):
        if state.is_end_state and not state.outcome:
            issues.append(
                Issue(
                    "warning",
                    END_STATE_WITHOUT_OUTCOME,
                    f"states[{si}]",
                    f"end state '{state.name}' has no outcome tag.",
                )
            )

    # 2. Duplicate targets in a transition
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if move.targets and len(move.targets) != len(set(move.targets)):
            issues.append(
                Issue(
                    "warning",
                    DUPLICATE_TARGETS,
                    f"transitions[{ti}].targets",
                    f"transition has duplicate targets: {move.targets}.",
                )
            )

    # 3. Strict lint (off by default): states that wait on humans with no timer
    if strict_lint:
        for si, state in enumerate(defn.states):
            if state.is_end_state:
                continue
            out_moves = [t for t in defn.transitions if state.name in t.from_states]
            if out_moves and all(m.trigger == "manual" for m in out_moves):
                has_timer = any(m.trigger == "timer" for m in out_moves)
                if not has_timer:
                    issues.append(
                        Issue(
                            "warning",
                            HUMAN_WAIT_WITHOUT_TIMER,
                            f"states[{si}]",
                            f"state '{state.name}' waits on human input with no timer fallback.",
                        )
                    )

    return issues
