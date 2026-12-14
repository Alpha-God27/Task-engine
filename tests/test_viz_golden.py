"""VIZ-10: golden-file tests for the reference workflows.

A golden file is a full expected output committed next to the code. It catches the
things a structural assertion misses: an edge label that silently loses its roles,
a timer that stops being dashed, a node order that changes and makes every diff
noisy.

Two rules make these tests worth having:

* **A failure prints the diff**, so the change is reviewable rather than "expected
  X, got Y" over 40 lines.
* **Regenerating is a deliberate act** (`tests/golden/regenerate.py`), not something
  the test does on failure. A golden test that rewrites itself on failure tests
  nothing.
"""

from __future__ import annotations

import difflib
from pathlib import Path

import pytest

from workflow_engine.schema import load_definition
from workflow_engine.viz import (
    build_graph,
    build_hierarchy,
    hierarchy_to_mermaid,
    to_dot,
    to_mermaid,
)

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = Path(__file__).resolve().parent / "golden"
EXAMPLES = ROOT / "examples"

#: VIZ-10 names the four reference workflows; the rest exercise things the first
#: four do not — audit-check is small, Payment has two timers and a three-level
#: child chain.
WORKFLOWS = [
    "DocumentApproval.json",
    "Requisition.json",
    "Application.json",
    "InterviewRound.json",
    "audit-check.json",
    "Payment.json",
    "PaymentCharge.json",
    "ChargeAttempt.json",
]

#: Roots whose hierarchy is also a golden.
HIERARCHIES = ["Requisition", "Payment"]


def _diff(expected: str, actual: str, label: str) -> str:
    return "".join(
        difflib.unified_diff(
            expected.splitlines(keepends=True),
            actual.splitlines(keepends=True),
            fromfile=f"golden/{label}",
            tofile=f"actual/{label}",
        )
    )


def _assert_matches(name: str, actual: str) -> None:
    path = GOLDEN / name
    assert path.exists(), (
        f"{path} is missing; run `uv run python tests/golden/regenerate.py`"
    )
    expected = path.read_text(encoding="utf-8")
    if actual != expected:
        pytest.fail(
            f"{name} changed. If the change is intended, regenerate and review "
            f"the diff:\n\n" + _diff(expected, actual, name)
        )


# ===========================================================================
@pytest.mark.parametrize("filename", WORKFLOWS)
def test_mermaid_matches_golden(filename):
    """VIZ-01: the Mermaid output, byte for byte."""
    defn = load_definition(EXAMPLES / filename)
    _assert_matches(f"{Path(filename).stem}.mmd", to_mermaid(build_graph(defn)) + "\n")


@pytest.mark.parametrize("filename", WORKFLOWS)
def test_dot_matches_golden(filename):
    """VIZ-02: the DOT output, byte for byte."""
    defn = load_definition(EXAMPLES / filename)
    _assert_matches(f"{Path(filename).stem}.dot", to_dot(build_graph(defn)) + "\n")


def test_hierarchy_matches_golden():
    """VIZ-08: the workflow trees, including the three-level payment chain."""
    by_name = {
        load_definition(EXAMPLES / f).name: load_definition(EXAMPLES / f)
        for f in WORKFLOWS
    }

    def resolve(name: str):
        return by_name[name]

    from workflow_engine.viz import hierarchy_to_dot

    for root_name in HIERARCHIES:
        tree = build_hierarchy(root_name, resolve=resolve)
        _assert_matches(f"{root_name}.hierarchy.mmd",
                        hierarchy_to_mermaid(tree) + "\n")
        _assert_matches(f"{root_name}.hierarchy.dot",
                        hierarchy_to_dot(tree) + "\n")


# ===========================================================================
class TestGoldenContentIsMeaningful:
    """A golden file that has lost its content would still "match".

    These assertions pin the parts of the output the spec actually promises, so a
    regenerated golden that silently dropped the roles or the dashed timer would
    still fail.
    """

    def test_application_mermaid_has_both_kinds_of_edge(self):
        """VIZ-05: timer AND child-event both present in Application.

        They are `[timer]` / `[child]` label prefixes, not dashed arrows:
        stateDiagram-v2 rejects `-.->` outright and the page then renders nothing.
        """
        text = (GOLDEN / "Application.mmd").read_text(encoding="utf-8")
        assert "[timer] P14D / expire_screening" in text
        assert "[child] interview / evaluate_interview_results" in text
        assert "-.->" not in text

    def test_document_approval_marks_start_and_end(self):
        """VIZ-04: [*] on both ends, and the outcome is visible."""
        text = (GOLDEN / "DocumentApproval.mmd").read_text(encoding="utf-8")
        assert "[*] --> Draft" in text
        assert "Approved --> [*]" in text
        assert "outcome: approved" in text

    def test_manual_edges_carry_action_and_roles(self):
        """VIZ-05: manual = action + roles."""
        text = (GOLDEN / "DocumentApproval.mmd").read_text(encoding="utf-8")
        assert "submit [author/contributor]" in text

    def test_dot_uses_shapes_for_start_and_end(self):
        """VIZ-04 in DOT: shape, not text."""
        text = (GOLDEN / "InterviewRound.dot").read_text(encoding="utf-8")
        assert "shape=circle" in text
        assert "shape=doublecircle" in text

    def test_dot_timer_edges_are_dashed(self):
        text = (GOLDEN / "InterviewRound.dot").read_text(encoding="utf-8")
        assert "style=dashed" in text
        assert "P7D / interview_no_show" in text

    def test_hierarchy_names_all_three_levels(self):
        """VIZ-08: the tree is complete, and the relationship is legible."""
        text = (GOLDEN / "Requisition.hierarchy.mmd").read_text(encoding="utf-8")
        for name in ("Requisition", "Application", "InterviewRound"):
            assert name in text
        # dashed + cardinality, not a solid "flows into" arrow
        assert '-.->|"application 1..N"|' in text
        assert '-.->|"interview 1..N"|' in text

    def test_hierarchy_shapes_encode_depth(self):
        """The root is a stadium; every child is a trapezium.

        A child workflow is a process in its own right, so it gets a process
        shape. The two orientations keep the depth readable: trapezium for a
        middle level, inverted trapezium for a leaf.
        """
        text = (GOLDEN / "Requisition.hierarchy.mmd").read_text(encoding="utf-8")
        assert '(["Requisition<br/>' in text       # stadium = root
        assert '[/"Application<br/>' in text       # trapezium = middle
        assert '[\\"InterviewRound<br/>' in text  # inverted trapezium = leaf

    def test_hierarchy_dot_has_shape_parity(self):
        """DOT must mean the same thing as Mermaid: ellipse root, trapezium children."""
        text = (GOLDEN / "Requisition.hierarchy.dot").read_text(encoding="utf-8")
        assert "shape=ellipse" in text
        assert "shape=trapezium" in text
        assert "shape=invtrapezium" in text
        assert "style=dashed" in text


# ===========================================================================
class TestGoldensAreCurrent:
    def test_every_reference_workflow_has_a_golden(self):
        for filename in WORKFLOWS:
            stem = Path(filename).stem
            assert (GOLDEN / f"{stem}.mmd").exists(), f"missing {stem}.mmd"
            assert (GOLDEN / f"{stem}.dot").exists(), f"missing {stem}.dot"

    def test_regenerate_script_is_runnable(self):
        """The regeneration path must not rot either."""
        script = GOLDEN / "regenerate.py"
        assert script.exists()
        assert "WORKFLOWS" in script.read_text(encoding="utf-8")
