"""VAL-10, VAL-14, VAL-20: the publish gate.

Why this class exists: `versioning.DefinitionService` runs the gate on publish,
and `validation.publish` knows how to check a definition against a registry. The
gap was that nothing connected them, so "publish" only checked storage rules.

The gate closes it. On publish it:

  1. checks the definition is structurally valid (VAL-01..20)
  2. checks every UDF named exists in the live registry        (VAL-10)
  3. checks every relation points to a workflow that is published, or to one
     in the same publish batch                                  (VAL-14)
  4. returns the findings; versioning raises if any is an error

It returns `Issue`s, which is the shape `versioning.DefinitionService.gate`
expects (it looks at `.severity`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from workflow_engine.schema.json_serializer import WorkflowDefinition
from workflow_engine.udf.registry import UdfRegistry
from workflow_engine.validation.bundle import check_relations_point_to_published_workflows
from workflow_engine.validation.issues import Issue
from workflow_engine.validation.registry import ValidatorRegistry, check_roles_known, check_udfs_registered
from workflow_engine.validation.runner import validate_definition


class PublishGate:
    """A callable gate for versioning.DefinitionService.

    `others` maps workflow name -> body for every latest-published workflow plus
    the other drafts in the same publish batch, which is what VAL-14 needs.
    """

    def __init__(self, registry: UdfRegistry, *, roles: Any = None) -> None:
        self._registry = registry
        self._roles = roles

    def __call__(
        self, body: Mapping[str, Any], others: Mapping[str, Mapping[str, Any]]
    ) -> list[Issue]:
        definition = _as_definition(body)
        registry = ValidatorRegistry(udfs=self._registry.udfs, roles=self._roles)

        issues = list(validate_definition(definition, registry=registry))

        # VAL-14 part 2: relations must resolve to published workflows, or to a
        # workflow being published in this same batch (which `others` includes).
        known = set(others.keys()) | {definition.name}
        bundle = {definition.name: definition}
        for name, other_body in others.items():
            try:
                bundle[name] = _as_definition(other_body)
            except Exception:  # noqa: BLE001 - a bad sibling must not hide our findings
                continue
        issues.extend(
            check_relations_point_to_published_workflows(bundle, known_workflows=known)
        )

        return issues

    def __repr__(self) -> str:
        return f"PublishGate(udfs={len(self._registry)}, roles={self._roles is not None})"


def _as_definition(body: Mapping[str, Any]) -> WorkflowDefinition:
    """A stored body may be frozen; load_definition accepts any Mapping."""
    from workflow_engine.schema import load_definition

    if isinstance(body, WorkflowDefinition):
        return body
    return load_definition(body)


__all__ = ["PublishGate", "check_roles_known", "check_udfs_registered"]
