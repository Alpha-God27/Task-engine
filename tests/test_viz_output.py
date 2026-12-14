"""Writing diagrams to disk — the answer to "where are the visualisations?".

`export_graph` returns a string. That is right for a REPL and useless for a wiki,
a design review or a committed `docs/` folder. These tests cover the writing half.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from workflow_engine import Config, Engine
from workflow_engine.testing import fixed_registry, make_definition
from workflow_engine.viz import (
    build_graph,
    graphviz_available,
    write_graph,
)


@pytest.fixture
def engine():
    eng = Engine(Config(registry=fixed_registry(go="Done")))
    eng.deploy(make_definition("Demo"))
    yield eng
    eng.close()


class TestWriteGraph:
    def test_it_writes_every_text_format(self, tmp_path):
        graph = build_graph(make_definition_graph())
        written = write_graph(tmp_path, "Demo", graph=graph,
                              formats=("mermaid", "dot", "html", "md"))
        names = sorted(p.name for p in written)
        assert names == ["Demo.dot", "Demo.html", "Demo.md", "Demo.mmd"]
        for path in written:
            assert path.exists() and path.stat().st_size > 0

    def test_it_creates_the_directory(self, tmp_path):
        target = tmp_path / "nested" / "diagrams"
        graph = build_graph(make_definition_graph())
        write_graph(target, "Demo", graph=graph, formats=("mermaid",))
        assert (target / "Demo.mmd").exists()

    def test_the_mermaid_file_is_the_same_text_export_graph_returns(self, engine, tmp_path):
        out = engine.export_graph("Demo")
        written = write_graph(
            tmp_path, "Demo",
            graph=build_graph(engine._definition_for_export("Demo")),
            formats=("mermaid",),
        )
        assert written[0].read_text(encoding="utf-8").strip() == out.strip()

    def test_an_unknown_format_is_refused(self, tmp_path):
        graph = build_graph(make_definition_graph())
        with pytest.raises(ValueError, match="unknown format"):
            write_graph(tmp_path, "Demo", graph=graph, formats=("pdf",))

    def test_export_to_needs_a_graph_or_a_hierarchy(self, tmp_path):
        with pytest.raises(ValueError, match="graph=|hierarchy="):
            write_graph(tmp_path, "Demo", formats=("mermaid",))

    def test_a_hierarchy_now_has_dot_too(self, tmp_path):
        """A hierarchy used to skip DOT; it now has shape parity with Mermaid.

        Shape carries the depth in both renderers (ellipse / hexagon / box), so
        the two outputs describe the same tree rather than drifting apart.
        """
        from workflow_engine.viz import HierarchyNode

        root = HierarchyNode(workflow="Parent", version=1)
        root.children.append(HierarchyNode(workflow="Kid", version=1,
                                           relation="kid"))
        written = write_graph(tmp_path, "P.hierarchy", hierarchy=root,
                              formats=("mermaid", "dot", "html"))
        names = sorted(p.name for p in written)
        assert names == ["P.hierarchy.dot", "P.hierarchy.html", "P.hierarchy.mmd"]
        dot = (tmp_path / "P.hierarchy.dot").read_text(encoding="utf-8")
        assert "digraph" in dot
        assert "shape=ellipse" in dot        # the root
        assert "1..N" in dot                 # cardinality on the edge


class TestHtmlOutput:
    def test_the_page_embeds_the_mermaid_source(self, tmp_path):
        graph = build_graph(make_definition_graph())
        path = write_graph(tmp_path, "Demo", graph=graph, formats=("html",))[0]
        html = path.read_text(encoding="utf-8")
        assert "stateDiagram-v2" in html
        assert "Start --> Done" in html
        assert 'class="mermaid"' in html

    def test_the_page_embeds_the_dot_source(self, tmp_path):
        graph = build_graph(make_definition_graph())
        path = write_graph(tmp_path, "Demo", graph=graph, formats=("html",))[0]
        html = path.read_text(encoding="utf-8")
        assert 'digraph "Demo"' in html

    def test_it_is_one_self_contained_file(self, tmp_path):
        """No local assets: the page only needs the Mermaid CDN."""
        graph = build_graph(make_definition_graph())
        path = write_graph(tmp_path, "Demo", graph=graph, formats=("html",))[0]
        html = path.read_text(encoding="utf-8")
        assert "cdn.jsdelivr.net" in html
        # nothing else is written next to it
        assert [p.name for p in tmp_path.iterdir()] == ["Demo.html"]

    def test_the_page_is_light_regardless_of_the_os_theme(self, tmp_path):
        """A diagram is a document; it must not invert on a dark-mode machine.

        The first version used `color-scheme: light dark`, so on a dark-mode OS the
        page went near-black and the diagram vanished. Both the page and Mermaid's
        own palette are now pinned to light.
        """
        graph = build_graph(make_definition_graph())
        path = write_graph(tmp_path, "Demo", graph=graph, formats=("html",))[0]
        html = path.read_text(encoding="utf-8")

        # the DECLARATION must be plain `light`; the explanatory comment above it
        # mentions the old value and must not be what the check matches.
        assert ":root { color-scheme: light; }" in html
        assert ":root { color-scheme: light dark; }" not in html
        assert "background: #ffffff" in html
        # and Mermaid is told the same thing, or it draws dark nodes on our page
        assert 'background: "#ffffff"' in html

    def test_the_legend_describes_what_the_output_actually_contains(self, tmp_path):
        """The legend drifted once already: it said 'dashed' after dashing was gone."""
        graph = build_graph(make_definition_graph())
        path = write_graph(tmp_path, "Demo", graph=graph, formats=("html",))[0]
        html = path.read_text(encoding="utf-8")
        assert "[timer]" in html
        assert "[child]" in html
        assert "dashed" not in html
        assert "dotted" not in html


class TestSvgRender:
    def test_graphviz_availability_is_reported_honestly(self):
        assert isinstance(graphviz_available(), bool)

    @pytest.mark.skipif(not graphviz_available(), reason="Graphviz not installed")
    def test_it_renders_svg_when_graphviz_is_present(self, tmp_path):
        graph = build_graph(make_definition_graph())
        written = write_graph(tmp_path, "Demo", graph=graph, formats=("svg",))
        svg = written[0].read_text(encoding="utf-8")
        assert svg.lstrip().startswith("<?xml") or "<svg" in svg

    def test_svg_without_graphviz_says_how_to_fix_it(self, tmp_path):
        if graphviz_available():
            pytest.skip("Graphviz is installed here")
        graph = build_graph(make_definition_graph())
        with pytest.raises(RuntimeError, match=r"\[viz\]|Graphviz"):
            write_graph(tmp_path, "Demo", graph=graph, formats=("svg",))


class TestEngineExportTo:
    def test_it_writes_a_file_per_workflow(self, engine, tmp_path):
        written = engine.export_to(tmp_path)
        assert {p.name for p in written} >= {
            "Demo.mmd", "Demo.dot", "Demo.html", "Demo.md"
        }

    def test_it_can_write_the_hierarchy_too(self, tmp_path):
        eng = Engine(Config(registry=fixed_registry(go="Done")))
        eng.deploy(
            make_definition("Parent",
                            relations={"kid": "Kid"}),
            make_definition("Kid"),
        )
        try:
            written = eng.export_to(tmp_path, names=["Parent", "Kid"],
                                    hierarchy="Parent")
            assert any(p.name.startswith("Parent.hierarchy") for p in written)
        finally:
            eng.close()

    def test_it_can_overlay_an_instance(self, engine, tmp_path):
        inst = engine.create_instance("Demo").instance
        engine.fire(inst.id, "go", actor="a", roles={"user"})
        written = engine.export_to(tmp_path, names=["Demo"],
                                   instance_id=inst.id, formats=("mermaid",))
        text = written[0].read_text(encoding="utf-8")
        assert "<<current>>" in text
        assert "**taken**" in text


class TestCommittedDiagrams:
    """docs/diagrams/ is generated output; it must stay generated and current."""

    def test_the_docs_folder_exists_and_has_an_index(self):
        docs = Path(__file__).resolve().parent.parent / "docs" / "diagrams"
        assert (docs / "index.html").exists(), (
            "run `uv run python docs/diagrams/generate.py`"
        )

    def test_every_reference_workflow_has_a_diagram(self):
        docs = Path(__file__).resolve().parent.parent / "docs" / "diagrams"
        for name in ("DocumentApproval", "Requisition", "Application",
                     "InterviewRound", "AuditCheck"):
            assert (docs / f"{name}.mmd").exists(), f"missing {name}.mmd"
            assert (docs / f"{name}.html").exists(), f"missing {name}.html"

    def test_the_committed_mermaid_matches_the_current_renderer(self):
        """Generated docs must not drift from the code that generates them."""
        from workflow_engine.schema import load_definition
        from workflow_engine.viz import to_mermaid

        root = Path(__file__).resolve().parent.parent
        docs = root / "docs" / "diagrams"
        pairs = [
            ("DocumentApproval", "DocumentApproval.json"),
            ("Requisition", "Requisition.json"),
            ("Application", "Application.json"),
            ("InterviewRound", "InterviewRound.json"),
        ]
        for stem, filename in pairs:
            defn = load_definition(root / "examples" / filename)
            actual = to_mermaid(build_graph(defn))
            committed = (docs / f"{stem}.mmd").read_text(encoding="utf-8").strip()
            assert actual.strip() == committed, (
                f"{stem}.mmd is stale; run `uv run python docs/diagrams/generate.py`"
            )


def make_definition_graph():
    """A tiny loaded definition, for tests that do not need an engine."""
    from workflow_engine.schema import load_definition

    return load_definition(make_definition("Demo"))
