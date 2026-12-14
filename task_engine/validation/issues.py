"""What the validator returns: a list of Issues, never an exception per problem."""

from dataclasses import dataclass
from typing import Literal

Severity = Literal["error", "warning"]

# Canonical issue codes matching tasks.md VAL rules
NO_START_STATE = "NO_START_STATE"                         # VAL-01
NO_END_STATE = "NO_END_STATE"                             # VAL-02
DUPLICATE_STATE_NAME = "DUPLICATE_STATE_NAME"             # VAL-03
UNKNOWN_FROM_STATE = "UNKNOWN_FROM_STATE"                 # VAL-04
UNKNOWN_TARGET_STATE = "UNKNOWN_TARGET_STATE"             # VAL-04
EMPTY_TARGETS = "EMPTY_TARGETS"                           # VAL-05
DUPLICATE_ACTION_FOR_STATE = "DUPLICATE_ACTION_FOR_STATE" # VAL-06
END_STATE_HAS_TRANSITIONS = "END_STATE_HAS_TRANSITIONS"   # VAL-07
UNREACHABLE_STATE = "UNREACHABLE_STATE"                   # VAL-08
DEAD_END_STATE = "DEAD_END_STATE"                         # VAL-09
TRAP_STATE = "TRAP_STATE"                                 # VAL-09
UNKNOWN_UDF = "UNKNOWN_UDF"                               # VAL-10
MISSING_UDF_REGISTRY = "MISSING_UDF_REGISTRY"             # VAL-10
MISSING_ALLOWED_ROLES = "MISSING_ALLOWED_ROLES"           # VAL-11
INCONSISTENT_TRIGGER_FIELDS = "INCONSISTENT_TRIGGER_FIELDS" # VAL-12
INVALID_TIMER_DURATION = "INVALID_TIMER_DURATION"         # VAL-13
UNDECLARED_RELATION = "UNDECLARED_RELATION"               # VAL-14
UNKNOWN_RELATION_WORKFLOW = "UNKNOWN_RELATION_WORKFLOW"   # VAL-14
RELATION_CYCLE = "RELATION_CYCLE"                         # VAL-15
MAX_RELATION_DEPTH_EXCEEDED = "MAX_RELATION_DEPTH_EXCEEDED" # VAL-15
OUTCOME_ON_NON_END_STATE = "OUTCOME_ON_NON_END_STATE"     # VAL-16
END_STATE_WITHOUT_OUTCOME = "END_STATE_WITHOUT_OUTCOME"   # VAL-17
DUPLICATE_TARGETS = "DUPLICATE_TARGETS"                   # VAL-17
HUMAN_WAIT_WITHOUT_TIMER = "HUMAN_WAIT_WITHOUT_TIMER"     # VAL-17
UNKNOWN_ROLE = "UNKNOWN_ROLE"                             # Role warning

ALL_VALIDATION_CODES = frozenset({
    NO_START_STATE,
    NO_END_STATE,
    DUPLICATE_STATE_NAME,
    UNKNOWN_FROM_STATE,
    UNKNOWN_TARGET_STATE,
    EMPTY_TARGETS,
    DUPLICATE_ACTION_FOR_STATE,
    END_STATE_HAS_TRANSITIONS,
    UNREACHABLE_STATE,
    DEAD_END_STATE,
    TRAP_STATE,
    UNKNOWN_UDF,
    MISSING_UDF_REGISTRY,
    MISSING_ALLOWED_ROLES,
    INCONSISTENT_TRIGGER_FIELDS,
    INVALID_TIMER_DURATION,
    UNDECLARED_RELATION,
    UNKNOWN_RELATION_WORKFLOW,
    RELATION_CYCLE,
    MAX_RELATION_DEPTH_EXCEEDED,
    OUTCOME_ON_NON_END_STATE,
    END_STATE_WITHOUT_OUTCOME,
    DUPLICATE_TARGETS,
    HUMAN_WAIT_WITHOUT_TIMER,
})


@dataclass(frozen=True)
class Issue:
    """One problem found in a blueprint.

    severity  "error" blocks publishing; "warning" is shown but allowed.
    code      A stable canonical code such as UNKNOWN_TARGET_STATE.
    path      Where the problem is, e.g. transitions[3].targets[0]
    message   A sentence a person can act on.
    """

    severity: Severity
    code: str
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity.upper():7} {self.code}  {self.path}: {self.message}"


def only_errors(issues: list[Issue]) -> list[Issue]:
    return [i for i in issues if i.severity == "error"]


def only_warnings(issues: list[Issue]) -> list[Issue]:
    return [i for i in issues if i.severity == "warning"]
