"""UDF-08 / UDF-09: the LiveWorkflows adapter over real instances.

udf/usage.py defines the port:

    live_instance_counts() -> {(workflow, version): non-terminal count}
    get_definition(name, version) -> a definition with .transitions[i].udf

This class implements it with an InstanceStore and the versioning service, so
`verify_live_udfs` finally works against the engine rather than a fake:

    verify_live_udfs(registry, LiveInstances(store, definitions))

Call that at startup. It raises MissingUdfError if a UDF used by a non-terminal
instance is not registered.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from workflow_engine.instances.store import InstanceFilter, InstanceStore


class LiveInstances:
    """The udf.usage.LiveWorkflows port, backed by stored instances."""

    def __init__(self, store: InstanceStore, definitions: Any) -> None:
        self._store = store
        self._definitions = definitions

    def live_instance_counts(self) -> Mapping[tuple[str, int], int]:
        """UDF-08: {(workflow, version): count} for every NON-TERMINAL instance.

        A terminal instance cannot run another UDF, so it is not a reason to
        keep an old UDF registered.
        """
        counts: dict[tuple[str, int], int] = {}
        # walk each workflow/version once; terminal-ness needs the definition
        seen: set[tuple[str, int]] = set()
        offset = 0
        page_size = 500
        while True:
            page = self._store.list_instances(
                InstanceFilter(), limit=page_size, offset=offset
            )
            for instance in page:
                key = (instance.workflow, instance.workflow_version)
                seen.add(key)
            offset += page_size
            if offset >= page.total:
                break

        for workflow, version in seen:
            defn = self._definition(workflow, version)
            end_states = {s.name for s in defn.states if s.is_end_state}
            page = self._store.list_instances(
                InstanceFilter(
                    workflow=workflow,
                    version=version,
                    states=tuple(sorted({s.name for s in defn.states} - end_states)),
                )
            )
            if page.total > 0:
                counts[(workflow, version)] = page.total
        return counts

    def get_definition(self, name: str, version: int) -> Any:
        return self._definition(name, version)

    # ---------------------------------------------------------------- internal
    def _definition(self, name: str, version: int) -> Any:
        return self._definitions.resolve_for_instance(_Ref(name, version)).definition

    def also_check(self) -> list[Any]:
        """Every latest published definition, so a workflow with zero live
        instances but a new UDF is still verified at startup."""
        out = []
        # list_names lives on the store; the service only exposes per-name lookups
        store = getattr(self._definitions, "_store", None)
        names = store.list_names() if store is not None else []
        for name in names:
            info = self._definitions.latest_published(name)
            if info is not None:
                out.append(self._definition(name, info.version))
        return out


class _Ref:
    """The (name, version) pair versioning's resolve_for_instance accepts."""

    def __init__(self, name: str, version: int) -> None:
        self.name = name
        self.version = version

    def __str__(self) -> str:
        return f"{self.name} v{self.version}"
