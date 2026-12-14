"""Cross-workflow checks across a bundle of definitions per tasks.md VAL-14 and VAL-15."""

from collections.abc import Callable, Mapping
from difflib import get_close_matches

from workflow_engine.schema.json_serializer import WorkflowDefinition
from workflow_engine.validation.issues import (
    MAX_RELATION_DEPTH_EXCEEDED,
    RELATION_CYCLE,
    UNKNOWN_RELATION_WORKFLOW,
    Issue,
)

Bundle = Mapping[str, WorkflowDefinition]


def _did_you_mean(name: str, known: list[str]) -> str:
    close = get_close_matches(name, known, n=1)
    return f" Did you mean '{close[0]}'?" if close else ""


def _prefix(wf_id: str, issue: Issue) -> Issue:
    return Issue(
        severity=issue.severity,
        code=issue.code,
        path=f"{wf_id}.{issue.path}",
        message=f"[{wf_id}] {issue.message}",
    )


# ---------------------------------------------------------------- VAL-14 (part 2)
def check_relations_point_to_published_workflows(
    bundle: Bundle, known_workflows: set[str] | None = None
) -> list[Issue]:
    """VAL-14: Relations are declared and point to published workflows in the bundle/batch."""
    known = set(bundle.keys())
    for d in bundle.values():
        if d.name:
            known.add(d.name)
    if known_workflows:
        known |= known_workflows
    known_sorted = sorted(known)
    issues = []

    for wf_id, defn in bundle.items():
        if not defn.relations:
            continue
        for rel_name, target_wf in defn.relations.items():
            if target_wf not in known:
                issues.append(
                    Issue(
                        "error",
                        UNKNOWN_RELATION_WORKFLOW,
                        f"{wf_id}.relations[{rel_name}]",
                        f"[{wf_id}] relation '{rel_name}' points to unknown workflow "
                        f"'{target_wf}'.{_did_you_mean(target_wf, known_sorted)}",
                    )
                )
    return issues


# ---------------------------------------------------------------- VAL-15
def check_relation_cycles_and_nesting(bundle: Bundle) -> list[Issue]:
    """VAL-15: No cycles through relations. Maximum nesting depth 5."""
    graph: dict[str, set[str]] = {}
    for wf_id, defn in bundle.items():
        children = set(defn.relations.values()) if defn.relations else set()
        graph[wf_id] = children
        if defn.name and defn.name != wf_id:
            graph[defn.name] = children

    issues: list[Issue] = []
    visited: set[str] = set()
    in_stack: set[str] = set()
    reported_cycles: set[frozenset[str]] = set()

    # 1. Directed cycle detection
    def dfs_cycles(node: str, path: list[str]) -> None:
        visited.add(node)
        in_stack.add(node)
        for child in sorted(graph.get(node, set())):
            if child in in_stack:
                idx = path.index(child)
                cycle = path[idx:] + [child]
                key = frozenset(cycle)
                if key not in reported_cycles:
                    reported_cycles.add(key)
                    issues.append(
                        Issue(
                            "error",
                            RELATION_CYCLE,
                            f"{cycle[0]}.relations",
                            f"circular relation detected: {' -> '.join(cycle)}.",
                        )
                    )
            elif child not in visited and child in graph:
                dfs_cycles(child, path + [child])
        in_stack.remove(node)

    for wf in sorted(bundle.keys()):
        if wf not in visited:
            dfs_cycles(wf, [wf])

    # 2. Maximum nesting depth 5 (chain of 5 passes, 6 fails)
    if not reported_cycles:
        memo: dict[str, int] = {}

        def get_depth(node: str) -> int:
            if node in memo:
                return memo[node]
            children = graph.get(node, set())
            valid_children = [c for c in children if c in graph]
            if not valid_children:
                memo[node] = 1
                return 1
            depth = 1 + max(get_depth(child) for child in valid_children)
            memo[node] = depth
            return depth

        for wf in bundle:
            d = get_depth(wf)
            if d > 5:
                issues.append(
                    Issue(
                        "error",
                        MAX_RELATION_DEPTH_EXCEEDED,
                        f"{wf}.relations",
                        f"relation nesting depth from '{wf}' is {d}, exceeding maximum depth of 5.",
                    )
                )

    return issues


BUNDLE_CHECKS: list[Callable[[Bundle], list[Issue]]] = [
    check_relations_point_to_published_workflows,
    check_relation_cycles_and_nesting,
]
