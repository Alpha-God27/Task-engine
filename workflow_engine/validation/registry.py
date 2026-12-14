"""Registry checks for registered UDFs and roles per tasks.md."""

from dataclasses import dataclass, field
from typing import Any

from workflow_engine.schema.json_serializer import WorkflowDefinition
from workflow_engine.validation.issues import (
    MISSING_UDF_REGISTRY,
    UNKNOWN_UDF,
    Issue,
)


@dataclass(frozen=True)
class ValidatorRegistry:
    """Describes the code-level symbols available to the workflow engine.

    `udfs` is any container with `__contains__` (a set, or a udf.UdfRegistry,
    which exposes the same `in` behaviour). `roles` is None when this project
    does not know the role vocabulary, which simply skips the warning.
    """

    udfs: Any = None
    roles: Any = None
    known_workflows: set[str] = field(default_factory=set)

    @classmethod
    def from_udf_registry(cls, registry: Any, roles: Any = None) -> "ValidatorRegistry":
        """Adapt a udf.UdfRegistry (or anything with `.udfs`) for publishing.

        `publish(defn, registry=default_registry)` is the obvious thing to write,
        so it is supported rather than crashing on a missing `.roles`.
        """
        udfs = getattr(registry, "udfs", registry)
        return cls(udfs=udfs, roles=roles)


def as_validator_registry(registry: Any) -> "ValidatorRegistry | None":
    """Accept either a ValidatorRegistry or a udf.UdfRegistry."""
    if registry is None:
        return None
    if isinstance(registry, ValidatorRegistry):
        return registry
    if hasattr(registry, "udfs"):
        return ValidatorRegistry.from_udf_registry(registry)
    return ValidatorRegistry(udfs=registry)


# ---------------------------------------------------------------- VAL-10
def check_udfs_registered(
    defn: WorkflowDefinition, registry: ValidatorRegistry | None
) -> list[Issue]:
    """VAL-10: Every UDF named exists in the registry."""
    if registry is None or registry.udfs is None:
        return [
            Issue(
                "error",
                MISSING_UDF_REGISTRY,
                "transitions",
                "UDF registry is missing; publishing requires all UDFs to be registered.",
            )
        ]

    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        if move.udf not in registry.udfs:
            issues.append(
                Issue(
                    "error",
                    UNKNOWN_UDF,
                    f"transitions[{ti}].udf",
                    f"UDF '{move.udf}' in transition '{move.action or ti}' is not registered.",
                )
            )
    return issues


def check_roles_known(
    defn: WorkflowDefinition, registry: ValidatorRegistry | None
) -> list[Issue]:
    """Warn if a role is unknown to the authorizer."""
    if registry is None or registry.roles is None:
        return []
    issues = []
    for ti_idx, move in enumerate(defn.transitions):
        ti = move.original_index if move.original_index is not None else ti_idx
        for ri, role in enumerate(move.allowed_roles):
            if role not in registry.roles:
                issues.append(
                    Issue(
                        "warning",
                        "UNKNOWN_ROLE",
                        f"transitions[{ti}].allowedRoles[{ri}]",
                        f"role '{role}' in transition '{move.action or ti}' is unknown to the authorizer.",
                    )
                )
    return issues
