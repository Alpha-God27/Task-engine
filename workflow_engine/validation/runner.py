"""Validation runner executing checks across single workflows and bundles per tasks.md."""

from collections.abc import Callable
from typing import Any, Literal

from workflow_engine.schema.json_serializer import DefinitionError, WorkflowDefinition
from workflow_engine.validation.bundle import (
    BUNDLE_CHECKS,
    Bundle,
    _prefix,
)
from workflow_engine.validation.dependencies import (
    check_manual_transition_roles,
    check_relations_declared,
    check_timer_durations,
    check_trigger_consistency,
)
from workflow_engine.validation.issues import Issue, only_errors
from workflow_engine.validation.registry import (
    ValidatorRegistry,
    as_validator_registry,
    check_roles_known,
    check_udfs_registered,
)
from workflow_engine.validation.structure import (
    check_action_names_unique_per_source_state,
    check_from_states_exist,
    check_has_end_state,
    check_has_start_state,
    check_no_dead_ends,
    check_no_moves_from_end_state,
    check_no_trap_states,
    check_outcome_only_on_end_states,
    check_state_names_unique,
    check_states_reachable,
    check_to_states_exist,
    check_val17_warnings,
)

Check = Callable[[WorkflowDefinition], list[Issue]]
RegistryCheck = Callable[[WorkflowDefinition, ValidatorRegistry], list[Issue]]

STRUCTURE_CHECKS: list[Check] = [
    check_has_start_state,                       # VAL-01
    check_has_end_state,                         # VAL-02
    check_state_names_unique,                    # VAL-03
    check_from_states_exist,                     # VAL-04
    check_to_states_exist,                       # VAL-04 & VAL-05
    check_action_names_unique_per_source_state,  # VAL-06
    check_no_moves_from_end_state,               # VAL-07
    check_states_reachable,                      # VAL-08
    check_no_dead_ends,                          # VAL-09
    check_no_trap_states,                        # VAL-09
    check_manual_transition_roles,               # VAL-11
    check_trigger_consistency,                   # VAL-12
    check_timer_durations,                       # VAL-13
    check_relations_declared,                    # VAL-14
    check_outcome_only_on_end_states,            # VAL-16
    check_val17_warnings,                        # VAL-17
]

GROUP_A_CHECKS = STRUCTURE_CHECKS

REGISTRY_CHECKS: list[RegistryCheck] = [
    check_udfs_registered,                       # VAL-10
    check_roles_known,
]


def _sort_issues(issues: list[Issue]) -> list[Issue]:
    return sorted(issues, key=lambda issue: issue.severity != "error")


def validate_definition(
    defn: WorkflowDefinition,
    checks: list[Check] | None = None,
    *,
    registry: ValidatorRegistry | None = None,
    lint: Literal["default", "strict"] = "default",
    strict_lint: bool = False,
) -> list[Issue]:
    """VAL-18 & VAL-19: Run all single-workflow checks and return ALL issues.

    pure function, needs no database.
    """
    is_strict_lint = strict_lint or (lint == "strict")
    issues: list[Issue] = []

    for check in STRUCTURE_CHECKS if checks is None else checks:
        if check is check_val17_warnings:
            issues.extend(check(defn, strict_lint=is_strict_lint))
        else:
            issues.extend(check(defn))

    if registry is not None:
        for reg_check in REGISTRY_CHECKS:
            issues.extend(reg_check(defn, registry))

    return _sort_issues(issues)


def validate_bundle(
    bundle: Bundle,
    registry: ValidatorRegistry | None = None,
    *,
    lint: Literal["default", "strict"] = "default",
    strict_lint: bool = False,
) -> list[Issue]:
    """Validate cross-workflow relations and all individual workflows in a bundle."""
    is_strict_lint = strict_lint or (lint == "strict")
    issues: list[Issue] = []

    # Single-workflow checks per workflow in bundle
    for wf_id, defn in bundle.items():
        for issue in validate_definition(
            defn, registry=registry, lint=lint, strict_lint=is_strict_lint
        ):
            issues.append(_prefix(wf_id, issue))

    # Cross-workflow bundle checks (VAL-14 & VAL-15)
    for b_check in BUNDLE_CHECKS:
        issues.extend(b_check(bundle))

    return _sort_issues(issues)


def ensure_valid(
    target: WorkflowDefinition | Bundle,
    *,
    registry: ValidatorRegistry | None = None,
    strict: bool = False,
    lint: Literal["default", "strict"] = "default",
    strict_lint: bool = False,
) -> list[Issue]:
    """Raise DefinitionError if any errors exist (or any warnings if strict=True).

    Accepts a single WorkflowDefinition or a bundle dict {name: defn}.
    """
    is_strict_lint = strict_lint or (lint == "strict")
    if isinstance(target, WorkflowDefinition):
        issues = validate_definition(
            target, registry=registry, lint=lint, strict_lint=is_strict_lint
        )
    else:
        issues = validate_bundle(
            target, registry=registry, lint=lint, strict_lint=is_strict_lint
        )

    blocking = issues if strict else only_errors(issues)
    if blocking:
        raise DefinitionError([str(issue) for issue in blocking])
    return issues


# ---------------------------------------------------------------- API-02 & VAL-20
def save_draft(
    target: WorkflowDefinition | Bundle,
    *,
    registry: ValidatorRegistry | None = None,
    lint: Literal["default", "strict"] = "default",
    strict_lint: bool = False,
) -> list[Issue]:
    """VAL-20: Runs on save (report).

    Returns all structured findings without raising or blocking.
    """
    is_strict_lint = strict_lint or (lint == "strict")
    if isinstance(target, WorkflowDefinition):
        return validate_definition(
            target, registry=registry, lint=lint, strict_lint=is_strict_lint
        )
    return validate_bundle(
        target, registry=registry, lint=lint, strict_lint=is_strict_lint
    )


def publish(
    target: WorkflowDefinition | Bundle,
    *,
    registry: ValidatorRegistry | Any,
    strict: bool = False,
    lint: Literal["default", "strict"] = "default",
    strict_lint: bool = False,
) -> list[Issue]:
    """VAL-20 & API-02: Runs on publish (errors block).

    Publishing requires a registry to verify every UDF exists. `registry` may be
    a ValidatorRegistry or a udf.UdfRegistry — the latter is what
    `publish(defn, registry=default_registry)` naturally looks like.

    Raises DefinitionError if any errors exist (or any warnings if strict=True).
    """
    resolved = as_validator_registry(registry)
    if resolved is None or resolved.udfs is None:
        raise DefinitionError(
            ["Cannot publish without a registry: UDF registry is required at publish time."]
        )
    return ensure_valid(
        target,
        registry=resolved,
        strict=strict,
        lint=lint,
        strict_lint=strict_lint,
    )


# Backward-compatible aliases
save_workflow = save_draft
publish_workflow = publish
