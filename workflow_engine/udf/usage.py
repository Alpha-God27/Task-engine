"""UDF-08 and UDF-09: which UDFs do live instances depend on?

Both functions work from a small interface (LiveWorkflows) that the persistence
layer will implement. A definition only needs `.name`, `.version` and
`.transitions`, each transition with a `.udf` attribute.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from workflow_engine.udf.errors import MissingUdfError
from workflow_engine.udf.registry import UdfRegistry


class LiveWorkflows(Protocol):
    def live_instance_counts(self) -> Mapping[tuple[str, int], int]:
        """{(workflow name, version): number of NON-terminal instances}"""
        ...

    def get_definition(self, name: str, version: int) -> Any: ...


@dataclass(frozen=True)
class UdfReference:
    workflow: str
    version: int
    instances: int  # non-terminal instances running on this exact version


@dataclass(frozen=True)
class UdfUsage:
    udf: str
    registered: bool
    references: tuple[UdfReference, ...]

    @property
    def total_instances(self) -> int:
        return sum(r.instances for r in self.references)


def _udfs_in(defn: Any) -> set[str]:
    return {t.udf for t in defn.transitions if getattr(t, "udf", None)}


def udf_usage_report(
    registry: UdfRegistry,
    source: LiveWorkflows,
    *,
    also_check: Iterable[Any] = (),
) -> list[UdfUsage]:
    """UDF-08: every UDF referenced by a definition that still has non-terminal
    instances, with the versions and instance counts that depend on it.

    also_check: extra definitions (for example the latest published version of
    each workflow, which new instances will use) to include with 0 instances.
    """
    refs: dict[str, list[UdfReference]] = {}
    seen: dict[str, set[tuple[str, int]]] = {}

    for (name, version), count in sorted(source.live_instance_counts().items()):
        if count <= 0:
            continue
        for udf in _udfs_in(source.get_definition(name, version)):
            refs.setdefault(udf, []).append(UdfReference(name, version, count))
            seen.setdefault(udf, set()).add((name, version))

    for defn in also_check:
        for udf in _udfs_in(defn):
            if (defn.name, defn.version) in seen.get(udf, set()):
                continue
            refs.setdefault(udf, []).append(UdfReference(defn.name, defn.version, 0))
            seen.setdefault(udf, set()).add((defn.name, defn.version))

    return [
        UdfUsage(udf=u, registered=u in registry, references=tuple(r))
        for u, r in sorted(refs.items())
    ]


def verify_live_udfs(
    registry: UdfRegistry,
    source: LiveWorkflows,
    *,
    also_check: Iterable[Any] = (),
) -> list[UdfUsage]:
    """UDF-09: call this at startup. Raises MissingUdfError if any UDF used by
    live instances is not in the registry; otherwise returns the report."""
    report = udf_usage_report(registry, source, also_check=also_check)
    missing = [u for u in report if not u.registered]
    if missing:
        lines = []
        for u in missing:
            where = ", ".join(
                f"{r.workflow} v{r.version} ({r.instances} live instances)"
                for r in u.references
            )
            lines.append(f"  - '{u.udf}' is used by {where}")
        raise MissingUdfError(
            f"startup check failed: {len(missing)} UDF(s) used by live instances "
            "are not registered:\n" + "\n".join(lines),
            missing,
        )
    return report
