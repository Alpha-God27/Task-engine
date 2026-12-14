"""VIZ-01..10: draw a definition without running it.

    engine.export_graph("DocumentApproval")          -> Mermaid (VIZ-01)
    engine.export_graph("DocumentApproval", fmt="dot")   -> Graphviz DOT (VIZ-02)
    engine.export_hierarchy("Requisition")           -> the workflow tree (VIZ-08)

Everything here is a PURE FUNCTION of a definition: no database, no instance, no
UDF execution. That is what lets VIZ-07 work — you can draw a draft that would
never pass validation, and the unreachable and dead-end states are marked, which
is the whole point of looking at it.

Graphviz rendering (VIZ-03, SVG/PNG) is deliberately not in the core: the core
never imports graphviz. `render()` is available only when the `viz` extra is
installed, and says so clearly when it is not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# shared model
# ---------------------------------------------------------------------------
@dataclass
class GraphNode:
    name: str
    is_start: bool = False
    is_end: bool = False
    outcome: str | None = None
    #: VIZ-07: unreachable from any start state
    unreachable: bool = False
    #: VIZ-07: no path to an end state
    dead_end: bool = False
    #: VIZ-06: the instance being drawn is sitting here
    current: bool = False
    #: VIZ-06: this state is on the path the instance has taken
    on_path: bool = False


@dataclass
class GraphEdge:
    #: the state this edge leaves
    source: str
    targets: tuple[str, ...]
    trigger: str
    udf: str
    action: str | None = None
    roles: tuple[str, ...] = ()
    after: str | None = None
    relation: str | None = None
    #: VIZ-06: the edge the instance actually took
    taken: bool = False
    #: VIZ-06: WHICH target was reached, when the edge offers several.
    taken_targets: tuple[str, ...] = ()


@dataclass
class Graph:
    """A definition flattened into nodes and edges, ready to render."""

    name: str
    version: int
    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[GraphEdge] = field(default_factory=list)

    def node(self, name: str) -> GraphNode | None:
        return next((n for n in self.nodes if n.name == name), None)


# ---------------------------------------------------------------------------
# building the graph
# ---------------------------------------------------------------------------
def _state_names(defn: Any) -> list[str]:
    return [s.name for s in defn.states]


def _reachable_from_start(defn: Any) -> set[str]:
    """VIZ-07: every state reachable from any start state."""
    starts = [s.name for s in defn.states if s.is_start_state]
    adjacency: dict[str, set[str]] = {s.name: set() for s in defn.states}
    for move in defn.transitions:
        for source in move.from_states:
            adjacency.setdefault(source, set()).update(move.targets)

    seen: set[str] = set()
    stack = list(starts)
    while stack:
        state = stack.pop()
        if state in seen:
            continue
        seen.add(state)
        stack.extend(adjacency.get(state, ()))
    return seen


def _can_reach_end(defn: Any) -> set[str]:
    """VIZ-07: every state that has a path to some end state."""
    ends = {s.name for s in defn.states if s.is_end_state}
    # reverse adjacency: which states can step INTO a given state
    reverse: dict[str, set[str]] = {s.name: set() for s in defn.states}
    for move in defn.transitions:
        for target in move.targets:
            reverse.setdefault(target, set()).update(move.from_states)

    seen: set[str] = set()
    stack = list(ends)
    while stack:
        state = stack.pop()
        if state in seen:
            continue
        seen.add(state)
        stack.extend(reverse.get(state, ()))
    return seen


def build_graph(
    defn: Any,
    *,
    instance: Any = None,
    history: Iterable[Any] | None = None,
) -> Graph:
    """Turn a definition (and optionally a live instance) into a Graph."""
    reachable = _reachable_from_start(defn)
    reaches_end = _can_reach_end(defn)

    path_states: set[str] = set()
    #: VIZ-06: the (from, to) hops the instance actually made. Keyed per PAIR, not
    #: per transition, because a transition with two targets (Completed | Failed)
    #: must be shown as "taken" only towards the target that was really reached.
    taken_hops: set[tuple[str, str]] = set()
    if history is not None:
        for entry in history:
            if entry.from_state:
                path_states.add(entry.from_state)
            path_states.add(entry.to_state)
            if entry.from_state:
                taken_hops.add((entry.from_state, entry.to_state))
    current_state = instance.state if instance is not None else None

    nodes = [
        GraphNode(
            name=s.name,
            is_start=s.is_start_state,
            is_end=s.is_end_state,
            outcome=getattr(s, "outcome", None),
            unreachable=s.name not in reachable,
            dead_end=s.name not in reaches_end and not s.is_end_state,
            current=s.name == current_state,
            on_path=s.name in path_states,
        )
        for s in defn.states
    ]

    edges = [
        GraphEdge(
            source=source,
            targets=tuple(move.targets),
            trigger=getattr(move, "trigger", "manual"),
            udf=move.udf,
            action=getattr(move, "action", None),
            roles=tuple(getattr(move, "allowed_roles", ()) or ()),
            after=getattr(move, "after", None),
            relation=getattr(move, "relation", None),
            # taken if ANY of this edge's targets was actually reached from here
            taken=any((source, t) in taken_hops for t in move.targets),
            taken_targets=tuple(t for t in move.targets if (source, t) in taken_hops),
        )
        for move in defn.transitions
        for source in move.from_states
    ]

    return Graph(name=defn.name, version=defn.version, nodes=nodes, edges=edges)


def edge_source(edge: GraphEdge) -> str:
    """Kept for callers that treated the source as an attribute of the pair."""
    return edge.source


# ---------------------------------------------------------------------------
# VIZ-01: Mermaid
# ---------------------------------------------------------------------------
_SAFE = re.compile(r"[^A-Za-z0-9_]")


def _mermaid_id(name: str) -> str:
    """Mermaid ids cannot hold spaces or punctuation; keep a readable form."""
    cleaned = _SAFE.sub("_", name)
    if cleaned and cleaned[0].isdigit():
        cleaned = "s_" + cleaned
    return cleaned or "state"


def _mermaid_escape(text: str) -> str:
    return text.replace('"', "'")


def to_mermaid(graph: Graph, *, highlight: bool = True) -> str:
    """VIZ-01/04/05/06/07: a `stateDiagram-v2` for the whole definition.

    **`stateDiagram-v2` has no dashed edges.** `A -.-> B` is a parse error there, so
    a diagram using it fails to render at all — the whole page shows "Syntax error
    in text". Verified against mermaid 10 with every variant (`-.->`, `-.-> B:`,
    with and without labels); all fail. DOT keeps real dashing (`style=dashed`).

    So the edge TYPE is carried in the label instead: `[timer]` and `[child]`
    prefixes. That is the honest trade: Mermaid loses the visual dashing, and the
    reader still gets the distinction.

    Everything else maps directly:

    * start/end markers are `[*]` (VIZ-04);
    * an end state keeps its outcome in the label (VIZ-04);
    * timer edges are prefixed `[timer]` with the duration (VIZ-05);
    * child-event edges are prefixed `[child]` with the relation (VIZ-05);
    * invalid states are marked in the label (VIZ-07);
    * the instance's path is `<<visited>>` / `<<current>>` / `**taken**` (VIZ-06).
    """
    lines = ["stateDiagram-v2"]

    for node in graph.nodes:
        sid = _mermaid_id(node.name)
        marks = []
        if node.unreachable:
            marks.append("unreachable")
        if node.dead_end:
            marks.append("dead end")
        if node.is_end and node.outcome:
            marks.append(f"outcome: {node.outcome}")
        label = _mermaid_escape(node.name)
        if marks:
            label = f"{label} [{', '.join(marks)}]"
        if highlight and node.current:
            label = f"{label} <<current>>"
        elif highlight and node.on_path:
            # VIZ-06: a state the instance has already been through.
            label = f"{label} <<visited>>"
        lines.append(f'    state "{label}" as {sid}')

    for node in graph.nodes:
        if node.is_start:
            lines.append(f"    [*] --> {_mermaid_id(node.name)}")
    for node in graph.nodes:
        if node.is_end:
            lines.append(f"    {_mermaid_id(node.name)} --> [*]")

    for edge in graph.edges:
        source = _mermaid_id(edge_source(edge))
        for target in edge.targets:
            label = _edge_label(edge)
            if highlight and target in edge.taken_targets:
                label = f"{label} **taken**"
            # Always a solid arrow: v2 has no dashed form.
            lines.append(f"    {source} --> {_mermaid_id(target)}{label}")

    # VIZ-07: unreachable/dead-end finding can be subtle; state it in plain words
    # too, so it is not dependent on a renderer showing the label.
    problems = [n for n in graph.nodes if n.unreachable or n.dead_end]
    if problems:
        lines.append("    %% problems")
        for node in problems:
            what = []
            if node.unreachable:
                what.append("unreachable from any start state")
            if node.dead_end:
                what.append("cannot reach an end state")
            lines.append(f"    %% {node.name}: {', '.join(what)}")

    return "\n".join(lines)


def _edge_label(edge: GraphEdge) -> str:
    """The label for one edge, with the trigger type as a prefix.

    `[timer]` / `[child]` instead of dashing, because stateDiagram-v2 has no
    dashed edges (see `to_mermaid`).
    """
    if edge.trigger == "timer":
        return f" : [timer] {_mermaid_escape(edge.after or 'timer')} / {edge.udf}"
    if edge.trigger == "child-event":
        return f" : [child] {edge.relation or 'child'} / {edge.udf}"
    roles = "/".join(edge.roles)
    parts = [edge.action or edge.udf]
    if roles:
        parts.append(f"[{roles}]")
    return " : " + " ".join(parts)


# ---------------------------------------------------------------------------
# VIZ-02: Graphviz DOT
# ---------------------------------------------------------------------------
def _dot_id(name: str) -> str:
    return f'"{name.replace(chr(34), chr(39))}"'


def to_dot(graph: Graph, *, highlight: bool = True) -> str:
    """VIZ-02/04/05/06/07: Graphviz DOT with real node styling.

    DOT can express what Mermaid cannot, so the start and end markers, outcomes
    and invalid states are shapes and colours here rather than text.
    """
    lines = [
        f'digraph "{graph.name}" {{',
        "    rankdir=LR;",
        '    node [shape=box, style="rounded,filled", fillcolor="#f4f4f5", '
        'fontname="Helvetica"];',
        '    edge [fontname="Helvetica", fontsize=10];',
    ]

    for node in graph.nodes:
        attrs = [_dot_id(node.name)]
        if node.is_start:
            attrs.append('shape=circle')
            attrs.append('fillcolor="#d1fae5"')
        if node.is_end:
            attrs.append('shape=doublecircle')
            outcome = f" ({node.outcome})" if node.outcome else ""
            attrs.append(f'label="{_dot_escape(node.name + outcome)}"')
        if node.unreachable or node.dead_end:
            attrs.append('color="#dc2626"')
            attrs.append('penwidth=2')
            problem = "unreachable" if node.unreachable else "dead end"
            attrs.append(f'xlabel="{problem}"')
        if node.current and highlight:
            attrs.append('peripheries=2')
            attrs.append('fillcolor="#fde68a"')
        elif node.on_path and highlight:
            attrs.append('fillcolor="#dbeafe"')
        lines.append("    " + " ".join(attrs) + ";")

    for edge in graph.edges:
        source = _dot_id(edge_source(edge))
        style = {
            "timer": 'style=dashed',
            "child-event": 'style=dotted',
        }.get(edge.trigger, "style=solid")
        label = _dot_edge_label(edge)
        for target in edge.targets:
            # VIZ-06: only the hop actually taken is highlighted, per target.
            colour = (
                'color="#2563eb", penwidth=2'
                if highlight and target in edge.taken_targets else ""
            )
            extra = " ".join(x for x in (style, colour,
                                         f'label="{_dot_escape(label)}"') if x)
            lines.append(f"    {source} -> {_dot_id(target)} [{extra}];")

    lines.append("}")
    return "\n".join(lines)


def _dot_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _dot_edge_label(edge: GraphEdge) -> str:
    if edge.trigger == "timer":
        return f"{edge.after} / {edge.udf}"
    if edge.trigger == "child-event":
        return f"{edge.relation} / {edge.udf}"
    roles = ",".join(edge.roles)
    return f"{edge.action or edge.udf}" + (f" [{roles}]" if roles else "")


# ---------------------------------------------------------------------------
# VIZ-08: hierarchy
# ---------------------------------------------------------------------------
@dataclass
class HierarchyNode:
    workflow: str
    version: int
    relation: str | None = None
    children: list["HierarchyNode"] = field(default_factory=list)


def build_hierarchy(
    name: str,
    *,
    version: int | None = None,
    resolve: Any = None,
    seen: set[str] | None = None,
) -> HierarchyNode:
    """VIZ-08: workflows as nodes, relations as edges.

    `resolve(name)` returns the definition for a workflow name (the caller has
    one: the definition store). A relation cycle stops at the repeat rather than
    recursing forever — VAL-15 forbids one, but a draft can still contain it, and
    a renderer must not hang on invalid input.
    """
    if resolve is None:
        raise TypeError("build_hierarchy needs resolve=callable(name) -> definition")
    defn = resolve(name)
    seen = seen or set()
    node = HierarchyNode(workflow=defn.name, version=defn.version)
    if defn.name in seen:
        return node
    seen.add(defn.name)
    for relation, child_name in getattr(defn, "relations", {}).items():
        child = build_hierarchy(child_name, resolve=resolve, seen=seen)
        child.relation = relation
        node.children.append(child)
    seen.discard(defn.name)
    return node


def hierarchy_to_dot(root: HierarchyNode) -> str:
    """VIZ-08 in Graphviz: the same tree, same depth encoding as the Mermaid form.

    Shape means the same thing in both renderers: an ellipse for the root, and a
    trapezium for every child, because a child workflow is also a process. The
    orientation carries the depth: `trapezium` for a middle level and
    `invtrapezium` for a leaf. Without that parity the two outputs would describe
    different trees.
    """
    depths: dict[str, int] = {}

    def walk(node: HierarchyNode, depth: int) -> None:
        depths.setdefault(node.workflow, depth)
        for child in node.children:
            walk(child, depth + 1)

    walk(root, 0)
    max_depth = max(depths.values()) if depths else 0

    nodes: dict[str, HierarchyNode] = {}

    def index(node: HierarchyNode) -> None:
        nodes.setdefault(node.workflow, node)
        for child in node.children:
            index(child)

    index(root)

    shapes = {
        "root": 'shape=ellipse, style="filled", fillcolor="#d1fae5", '
                'color="#065f46", penwidth=2',
        # a child is a process too: trapezium, oriented by depth
        "middle": 'shape=trapezium, style="filled", fillcolor="#fef3c7", '
                  'color="#92400e", penwidth=2',
        "leaf": 'shape=invtrapezium, style="filled,dashed", fillcolor="#f4f4f5", '
                'color="#52525b"',
        "deeper": 'shape=trapezium, style="filled", fillcolor="#ede9fe", '
                  'color="#5b21b6"',
    }

    lines = [
        f'digraph "{root.workflow}_hierarchy" {{',
        "    rankdir=LR;",
        '    node [fontname="Helvetica"];',
        '    edge [fontname="Helvetica", fontsize=10, style=dashed];',
    ]

    for name, node in nodes.items():
        role = _depth_role(depths[name], max_depth)
        lines.append(
            f'    "{name}" [label="{name}\\nv{node.version} · {role}", {shapes[role]}];'
        )

    emitted: set[tuple[str, str]] = set()

    def edges(node: HierarchyNode) -> None:
        for child in node.children:
            key = (node.workflow, child.workflow)
            if key not in emitted:
                emitted.add(key)
                lines.append(
                    f'    "{node.workflow}" -> "{child.workflow}" '
                    f'[label="{child.relation} 1..N"];'
                )
            edges(child)

    edges(root)
    lines.append("}")
    return "\n".join(lines)


def hierarchy_to_mermaid(root: HierarchyNode) -> str:
    """VIZ-08: the workflow tree — workflows as nodes, relations as edges.

    The previous version drew every workflow as an identical box joined by a solid
    arrow, which reads like a pipeline (A runs, then B) rather than containment
    (A owns B). Three changes make the relationship legible:

    * **Shape encodes depth AND kind.** The root is a stadium `([...])`. Every
      CHILD is a trapezium, because a child workflow is also a process — it runs
      states and transitions of its own, it is not a mere detail of the parent.
      The two trapezium orientations keep the depth readable: a middle level is
      `[/...\\]` (widening down) and a leaf is `[\\.../]` (widening up).
    * **Colour encodes depth** too, so a five-level tree still separates.
    * **Arrows are dashed and labelled with cardinality** (`charge 1..N`), which
      is what a parent-to-child relation actually is. A solid arrow reads as
      "flows into"; dashed reads as "spawns / relates to".

    Edges are declared BEFORE the nodes in the source on purpose: Mermaid resolves
    an edge's target id lazily, so declaring `w1 -.-> w2` first and then giving
    `w2` a shape always produces the intended shape. Declaring the node first and
    the edge second silently keeps the default rectangle.
    """
    lines = ["flowchart LR"]

    ids: dict[str, str] = {}
    counter = 0

    def ident(workflow: str) -> str:
        nonlocal counter
        if workflow not in ids:
            counter += 1
            ids[workflow] = f"w{counter}"
        return ids[workflow]

    # ---- collect nodes with their depth, before writing anything
    depth_of: dict[str, int] = {}

    def walk(node: HierarchyNode, depth: int) -> None:
        depth_of.setdefault(node.workflow, depth)
        for child in node.children:
            walk(child, depth + 1)

    walk(root, 0)
    max_depth = max(depth_of.values()) if depth_of else 0

    by_name: dict[str, HierarchyNode] = {}

    def index(node: HierarchyNode) -> None:
        by_name.setdefault(node.workflow, node)
        for child in node.children:
            index(child)

    index(root)

    # ---- edges first, so nodes can be declared with the right shape afterwards
    edges: list[str] = []
    emitted_edges: set[tuple[str, str]] = set()

    def edge_walk(node: HierarchyNode) -> None:
        for child in node.children:
            key = (node.workflow, child.workflow)
            if key not in emitted_edges:
                emitted_edges.add(key)
                # dashed: "owns / spawns", not "flows into". Cardinality says the
                # parent may have many children of this relation (PAR-06).
                edges.append(
                    f"    {ident(node.workflow)} -.->|\"{child.relation} 1..N\"| "
                    f"{ident(child.workflow)}"
                )
            edge_walk(child)

    edge_walk(root)
    lines.extend(edges)

    # ---- node declarations, shape by depth
    emitted: set[str] = set()

    def declare(node: HierarchyNode) -> None:
        if node.workflow in emitted:
            return
        emitted.add(node.workflow)
        depth = depth_of[node.workflow]
        role = _depth_role(depth, max_depth)
        wid = ident(node.workflow)
        label = f"{node.workflow}<br/><small>{role} · v{node.version}</small>"

        if depth == 0:
            lines.append(f'    {wid}(["{label}"])')        # stadium: the root
        elif depth == max_depth:
            # inverted trapezium: a leaf, but still a process of its own
            lines.append(f'    {wid}[\\"{label}"/]')
        else:
            # trapezium: an intermediate child, also a process
            lines.append(f'    {wid}[/"{label}"\\]')

    declare(root)
    for node in by_name.values():
        declare(node)

    # ---- one class per depth, so a deep tree still reads
    for depth in sorted({depth_of[n] for n in emitted}):
        role = _depth_role(depth, max_depth)
        lines.append(f"    classDef {role} {_DEPTH_STYLES[role]}")
    for name, depth in depth_of.items():
        if name in emitted:
            lines.append(f"    class {ident(name)} {_depth_role(depth, max_depth)}")

    return "\n".join(lines)


#: Colour + weight per depth role. Root stands out, the leaf is the lightest.
_DEPTH_STYLES = {
    "root": "fill:#d1fae5,stroke:#065f46,stroke-width:2px,color:#064e3b",
    "middle": "fill:#fef3c7,stroke:#92400e,stroke-width:2px,color:#78350f",
    "leaf": "fill:#f4f4f5,stroke:#52525b,stroke-width:1px,stroke-dasharray:4,color:#3f3f46",
    "deeper": "fill:#ede9fe,stroke:#5b21b6,stroke-width:1px,color:#4c1d95",
}


def _depth_role(depth: int, max_depth: int) -> str:
    if depth == 0:
        return "root"
    if depth == max_depth:
        return "leaf"
    if depth == 1:
        return "middle"
    return "deeper"


# ---------------------------------------------------------------------------
# VIZ-03: render, only when graphviz is installed
# ---------------------------------------------------------------------------
def graphviz_available() -> bool:
    """Whether `render()` can actually produce an image on this machine.

    Needs BOTH the Python package and the `dot` binary; having only one is the
    common failure and produces a confusing error deep inside graphviz.
    """
    try:
        import graphviz  # noqa: F401
    except ImportError:
        return False
    from shutil import which

    return which("dot") is not None


def render(dot_source: str, *, fmt: str = "svg") -> bytes:
    """Render DOT to SVG/PNG. Requires the optional `viz` extra.

    The core package never imports graphviz; this raises a clear error instead of
    an ImportError from three frames down. The message distinguishes "package not
    installed" from "binary not on PATH", because the fix differs.
    """
    try:
        import graphviz
    except ImportError as exc:      # pragma: no cover - depends on the environment
        raise RuntimeError(
            "rendering needs the optional dependency: pip install "
            "'workflow-engine[viz]'"
        ) from exc

    from shutil import which

    if which("dot") is None:        # pragma: no cover - depends on the environment
        raise RuntimeError(
            "the `dot` binary from Graphviz is not on PATH; install Graphviz "
            "(https://graphviz.org/download/) or use fmt='mermaid'/'dot'/'html'"
        )

    source = graphviz.Source(dot_source)
    return source.pipe(format=fmt)


# ---------------------------------------------------------------------------
# Where diagrams go: one call that WRITES files
# ---------------------------------------------------------------------------
#: Every format `write_graph` can emit, and whether it needs Graphviz.
OUTPUT_FORMATS = ("mermaid", "dot", "html", "svg", "png", "md")

#: The extension for each format.
_EXTENSIONS = {
    "mermaid": ".mmd",
    "dot": ".dot",
    "html": ".html",
    "svg": ".svg",
    "png": ".png",
    "md": ".md",
}


def write_graph(
    output_dir: str | Path,
    name: str,
    *,
    graph: Graph | None = None,
    hierarchy: HierarchyNode | None = None,
    formats: Iterable[str] = ("mermaid", "dot", "html"),
    highlight: bool = True,
) -> list[Path]:
    """Write a diagram to disk in every requested format. Returns the paths.

    This is the missing half of VIZ: `export_graph` returns a string, which is
    fine interactively and useless for "where are the diagrams?". One call now
    produces a `diagrams/` folder you can open, commit or paste into a wiki.

    `html` is the format that always works: a self-contained page that renders
    Mermaid in the browser and embeds the DOT source. `svg`/`png` need Graphviz.
    """
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    requested = list(formats)
    unknown = [f for f in requested if f not in OUTPUT_FORMATS]
    if unknown:
        raise ValueError(
            f"unknown format(s) {unknown}; choose from {', '.join(OUTPUT_FORMATS)}"
        )

    if graph is None and hierarchy is None:
        raise ValueError("write_graph needs either graph= or hierarchy=")

    mermaid = to_mermaid(graph, highlight=highlight) if graph else None
    dot_source = to_dot(graph, highlight=highlight) if graph else None
    if hierarchy is not None:
        mermaid = hierarchy_to_mermaid(hierarchy)
        dot_source = hierarchy_to_dot(hierarchy)

    for fmt in requested:
        path = out / f"{name}{_EXTENSIONS[fmt]}"
        if fmt == "mermaid":
            path.write_text((mermaid or "") + "\n", encoding="utf-8")
        elif fmt == "dot":
            if dot_source is None:
                # A hierarchy is a tree of workflows, not a state machine: it has
                # no DOT. Skip rather than fail the whole export.
                continue
            path.write_text(dot_source + "\n", encoding="utf-8")
        elif fmt == "md":
            body = ["```mermaid", mermaid or "", "```"]
            path.write_text("\n".join(body) + "\n", encoding="utf-8")
        elif fmt == "html":
            path.write_text(_html_page(name, mermaid=mermaid, dot=dot_source),
                            encoding="utf-8")
        elif fmt in ("svg", "png"):
            if dot_source is None:
                continue
            path.write_bytes(render(dot_source, fmt=fmt))
        written.append(path)

    return written


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{name} — workflow diagram</title>
<style>
  /* Explicitly light. `color-scheme: light dark` made these pages follow the
     reader's OS theme, so a dark-mode machine got white text on a near-black
     page and the diagram disappeared. A diagram is a document: it should look
     the same everywhere. */
  :root {{ color-scheme: light; }}
  html, body {{ background: #ffffff; color: #18181b; }}
  body {{ font: 15px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 60rem;
         padding: 0 1rem; }}
  h1 {{ font-size: 1.25rem; margin-bottom: .25rem; color: #18181b; }}
  .sub {{ color: #666; margin-top: 0; }}
  .legend {{ font-size: .85rem; color: #555; margin: 1rem 0 2rem; }}
  .legend code {{ background: #f4f4f5; color: #18181b; padding: .1rem .3rem;
                 border-radius: 3px; }}
  .mermaid {{ text-align: center; background: #ffffff; }}
  .mermaid svg {{ background: #ffffff; }}
  pre {{ background: #f4f4f5; color: #18181b; padding: 1rem; overflow: auto;
        border-radius: 6px; font-size: .8rem; }}
  details {{ margin-top: 2rem; }}
</style>
</head>
<body>
<h1>{name}</h1>
<p class="sub">workflow-engine diagram</p>
<p class="legend">
  <code>[timer]</code> fires after a duration &middot;
  <code>[child]</code> reacts to a child's change &middot;
  <code>[outcome]</code> end state &middot;
  <code>&laquo;current&raquo;</code> / <code>&laquo;visited&raquo;</code> instance path &middot;
  <code>**taken**</code> edge the instance followed
</p>
<div class="mermaid">
{diagram}
</div>
<details>
  <summary>Graphviz DOT source</summary>
  <pre>{dot}</pre>
</details>
<script type="module">
  import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.esm.min.mjs";
  mermaid.initialize({{
    startOnLoad: true,
    theme: "neutral",
    // Pin the diagram's own palette to light, so a dark-mode OS cannot invert it.
    themeVariables: {{
      background: "#ffffff",
      primaryColor: "#f4f4f5",
      primaryTextColor: "#18181b",
      primaryBorderColor: "#71717a",
      lineColor: "#3f3f46",
      fontFamily: "system-ui, sans-serif",
    }},
  }});
</script>
</body>
</html>
"""


def _html_page(name: str, *, mermaid: str | None, dot: str | None) -> str:
    """A self-contained page: Mermaid renders in the browser, DOT is shown raw."""
    return _HTML_TEMPLATE.format(
        name=name,
        diagram=mermaid or "(no Mermaid diagram)",
        dot=(dot or "(no DOT source)").replace("<", "&lt;"),
    )
