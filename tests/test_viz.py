"""VIZ-01..10: drawing a definition without running it.

The point of this feature is drawing a definition that would NOT pass validation
(VIZ-07), so several tests use deliberately broken definitions.
"""

from __future__ import annotations

import pytest

from workflow_engine import Config, Engine
from workflow_engine.testing import fixed_registry, make_definition


@pytest.fixture
def engine():
    eng = Engine(Config(registry=fixed_registry(go="Done", stay="Loop")))
    eng.deploy(make_definition("Demo"))
    yield eng
    eng.close()


@pytest.fixture
def examples_engine():
    from pathlib import Path

    from examples.udfs import build_registry

    root = Path(__file__).resolve().parent.parent
    eng = Engine(Config(registry=build_registry()))
    eng.deploy(*sorted(p for p in (root / "examples").glob("*.json")))
    yield eng
    eng.close()


# ===========================================================================
class TestMermaid:
    def test_it_emits_a_state_diagram(self, engine):
        out = engine.export_graph("Demo")
        assert out.startswith("stateDiagram-v2")
        assert "Start --> Done" in out

    def test_start_and_end_markers_are_drawn(self, engine):
        """VIZ-04: [*] on both ends."""
        out = engine.export_graph("Demo")
        assert "[*] --> Start" in out
        assert "Done --> [*]" in out

    def test_end_state_shows_its_outcome(self, engine):
        """VIZ-04: the outcome is part of the label, since Mermaid has no colour."""
        assert "outcome: done" in engine.export_graph("Demo")

    def test_a_manual_edge_names_action_and_roles(self, engine):
        """VIZ-05: manual -> action + roles."""
        out = engine.export_graph("Demo")
        assert "go [user]" in out

    def test_a_timer_edge_is_labelled_with_the_duration(self, examples_engine):
        """VIZ-05: timer edges carry their ISO duration.

        They used to be drawn with `-.->`, which stateDiagram-v2 does not support —
        the whole diagram failed to render. The type is now a `[timer]` prefix on a
        solid arrow. See tests/test_viz_renders.py for the browser proof.
        """
        out = examples_engine.export_graph("Application")
        assert "[timer] P14D / expire_screening" in out
        assert "-.->" not in out

    def test_a_child_event_edge_names_the_relation(self, examples_engine):
        """VIZ-05: child-event -> [child] + relation."""
        out = examples_engine.export_graph("Application")
        assert "[child] interview / evaluate_interview_results" in out

    def test_no_dashed_edges_are_ever_emitted(self, examples_engine):
        """Guards the render bug: `-.->` breaks the whole diagram."""
        for name in ("DocumentApproval", "Requisition", "Application",
                     "InterviewRound", "AuditCheck"):
            out = examples_engine.export_graph(name)
            assert "-.->" not in out, f"{name} still emits -.->"

    def test_an_instance_overlay_marks_the_current_state(self, engine):
        """VIZ-06: the instance's state is marked."""
        inst = engine.create_instance("Demo").instance
        out = engine.export_graph("Demo", instance_id=inst.id)
        assert "<<current>>" in out
        assert 'state "Start <<current>>"' in out

    def test_an_instance_overlay_marks_the_path_taken(self, engine):
        """VIZ-06 says "current state AND path taken".

        This was a real gap: the DOT output coloured the path but the Mermaid
        output dropped it, so `export_graph` said less than the spec promised
        depending on which format you asked for.
        """
        inst = engine.create_instance("Demo").instance
        engine.fire(inst.id, "go", actor="a", roles={"user"})

        out = engine.export_graph("Demo", instance_id=inst.id)
        # the state it left is still on the path, the state it reached is current
        assert 'state "Start <<visited>>"' in out
        assert 'state "Done [outcome: done] <<current>>"' in out

    def test_an_instance_overlay_marks_the_edge_taken(self, engine):
        """VIZ-06: the transition that fired is called out."""
        inst = engine.create_instance("Demo").instance
        engine.fire(inst.id, "go", actor="a", roles={"user"})
        out = engine.export_graph("Demo", instance_id=inst.id)
        assert "**taken**" in out

    def test_highlight_can_be_turned_off(self, engine):
        inst = engine.create_instance("Demo").instance
        engine.fire(inst.id, "go", actor="a", roles={"user"})
        from workflow_engine.viz import build_graph, to_mermaid

        defn = engine._definition_for_export("Demo")
        graph = build_graph(defn, instance=engine.get_instance(inst.id),
                            history=engine.get_history(inst.id))
        plain = to_mermaid(graph, highlight=False)
        assert "<<current>>" not in plain
        assert "**taken**" not in plain

    def test_dot_also_marks_the_path(self, engine):
        """The same information in DOT: colour, not a label."""
        inst = engine.create_instance("Demo").instance
        engine.fire(inst.id, "go", actor="a", roles={"user"})
        out = engine.export_graph("Demo", fmt="dot", instance_id=inst.id)
        assert 'fillcolor="#fde68a"' in out      # current
        assert 'fillcolor="#dbeafe"' in out      # visited
        assert 'penwidth=2' in out               # edge taken


# ===========================================================================
class TestDot:
    def test_it_emits_a_digraph(self, engine):
        out = engine.export_graph("Demo", fmt="dot")
        assert out.startswith('digraph "Demo"')
        assert out.rstrip().endswith("}")

    def test_start_and_end_are_shapes(self, engine):
        """VIZ-04 in DOT: shape, not text."""
        out = engine.export_graph("Demo", fmt="dot")
        assert "shape=circle" in out          # start
        assert "shape=doublecircle" in out    # end
        assert 'label="Done (done)"' in out

    def test_timer_edges_are_dashed(self, examples_engine):
        out = examples_engine.export_graph("Application", fmt="dot")
        assert "style=dashed" in out
        assert "P14D / expire_screening" in out

    def test_child_events_are_dotted(self, examples_engine):
        out = examples_engine.export_graph("Application", fmt="dot")
        assert "style=dotted" in out

    def test_an_unknown_format_is_refused(self, engine):
        with pytest.raises(ValueError, match="mermaid"):
            engine.export_graph("Demo", fmt="svg")


# ===========================================================================
class TestInvalidDrafts:
    """VIZ-07: it must work on a definition that would never pass validation."""

    def _unpublished_engine(self):
        """Build a definition straight from the loader, skipping the publish gate."""
        from workflow_engine.viz import build_graph

        body = make_definition(
            "Broken",
            states=[
                {"name": "Start", "is_start_state": True},
                {"name": "Orphan"},                        # unreachable
                {"name": "Trap"},                          # dead end
                {"name": "Done", "is_end_state": True, "outcome": "ok"},
            ],
            transitions=[
                {"from": ["Start"], "targets": ["Trap"], "udf": "go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["user"]},
                {"from": ["Trap"], "targets": ["Trap"], "udf": "stay",
                 "trigger": "manual", "action": "stay", "allowedRoles": ["user"]},
            ],
        )
        from workflow_engine.schema import load_definition

        return build_graph(load_definition(body))

    def test_an_unreachable_state_is_marked(self):
        graph = self._unpublished_engine()
        orphan = graph.node("Orphan")
        assert orphan is not None and orphan.unreachable

    def test_a_dead_end_state_is_marked(self):
        graph = self._unpublished_engine()
        trap = graph.node("Trap")
        assert trap is not None and trap.dead_end

    def test_the_marks_appear_in_mermaid(self):
        from workflow_engine.viz import to_mermaid

        out = to_mermaid(self._unpublished_engine())
        # Orphan is both unreachable AND a dead end: it has no way in and no way out
        assert 'state "Orphan [unreachable, dead end]"' in out
        assert 'state "Trap [dead end]"' in out
        assert "%% Orphan: unreachable" in out
        assert "%% Trap: cannot reach an end state" in out

    def test_the_marks_appear_in_dot(self):
        from workflow_engine.viz import to_dot

        out = to_dot(self._unpublished_engine())
        assert 'xlabel="unreachable"' in out
        assert 'xlabel="dead end"' in out
        assert 'color="#dc2626"' in out


# ===========================================================================
class TestHierarchy:
    def test_the_three_level_tree_renders(self, examples_engine):
        """VIZ-08: workflows as nodes, relations as edges.

        The edge is dashed and carries cardinality, and each depth has its own
        shape — a child relation is containment, not a pipeline step.
        """
        out = examples_engine.export_hierarchy("Requisition")
        assert out.startswith("flowchart LR")
        assert '(["Requisition<br/>' in out
        assert '-.->|"application 1..N"|' in out
        assert '-.->|"interview 1..N"|' in out
        # every CHILD is a trapezium: a child workflow is also a process
        assert '[\\"InterviewRound<br/>' in out

    def test_an_unknown_workflow_is_refused(self, engine):
        from workflow_engine import DefinitionNotFound

        with pytest.raises(DefinitionNotFound):
            engine.export_hierarchy("NoSuchWorkflow")

    def test_a_relation_cycle_does_not_hang(self):
        """VAL-15 forbids this, but a renderer must not recurse forever."""
        from workflow_engine.viz import build_hierarchy

        def body(name: str, child: str) -> dict:
            return {
                "name": name, "version": 1,
                "states": [{"name": "S", "is_start_state": True},
                           {"name": "E", "is_end_state": True, "outcome": "ok"}],
                "relations": {child.lower(): child},
                "transitions": [{"from": ["S"], "targets": ["E"], "udf": "go",
                                 "trigger": "manual", "action": "go",
                                 "allowedRoles": ["r"]}],
            }

        bodies = {"A": body("A", "B"), "B": body("B", "A")}

        class Resolver:
            def __call__(self, name):
                from workflow_engine.schema import load_definition
                return load_definition(bodies[name])

        root = build_hierarchy("A", resolve=Resolver())
        assert root.workflow == "A"
        # A -> B -> A stops at the repeat rather than recursing forever
        assert root.children[0].workflow == "B"

    def test_it_needs_a_resolver(self):
        from workflow_engine.viz import build_hierarchy

        with pytest.raises(TypeError, match="resolve"):
            build_hierarchy("A")


# ===========================================================================
class TestRender:
    def test_rendering_without_graphviz_says_how_to_install_it(self, monkeypatch):
        """VIZ-03 is optional: the core must not require graphviz."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "graphviz":
                raise ImportError("nope")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)

        from workflow_engine.viz import render

        with pytest.raises(RuntimeError, match=r"\[viz\]"):
            render("digraph {}")
