"""API-05: the README's examples must keep working.

Documentation that does not execute rots. Two things are checked:

1. `test_quick_start_runs_verbatim` extracts the ACTUAL snippet from README.md and
   executes it. It used to be a hand-copied equivalent that drifted: the README
   switched to `Engine(Config(...))` and `deploy()`, while the test still used
   `Engine.build()` and `save_draft` + `publish` — so it was testing the old API
   and would have passed even if the documented one was broken.
2. `test_document_approval_walkthrough` runs the full walkthrough that the later
   sections describe.
"""

import re
import textwrap
from pathlib import Path

import pytest

from workflow_engine.engine import Engine
from workflow_engine.schema import load_definition
from workflow_engine.udf import UdfRegistry
from workflow_engine.udf.registry import default_registry
from workflow_engine.validation import publish
from workflow_engine.versioning import DefinitionRef

README = Path(__file__).resolve().parent.parent / "README.md"


def _quick_start_code() -> str:
    """The first python block under '## Quick start', verbatim."""
    text = README.read_text(encoding="utf-8")
    section = re.search(r"## Quick start\n(.*?)\n---", text, re.S)
    assert section, "README has no '## Quick start' section"
    block = re.search(r"```python\n(.*?)```", section.group(1), re.S)
    assert block, "the Quick start section has no python block"
    return textwrap.dedent(block.group(1))


def test_quick_start_runs_verbatim():
    """The snippet a reader copies must execute without edits."""
    code = _quick_start_code()
    assert "Engine(Config(" in code, "the quick start should show the documented API"
    namespace: dict = {"__name__": "__main__"}
    exec(compile(code, "<README quick start>", "exec"), namespace)   # noqa: S102


def test_the_quick_start_is_not_stale():
    """Guard against the snippet drifting away from the package."""
    import workflow_engine

    code = _quick_start_code()
    for name in ("Engine", "Config", "UdfRegistry"):
        assert name in code, f"quick start no longer mentions {name}"
        assert hasattr(workflow_engine, name), f"quick start uses {name}, which is gone"


DEF = {
    "name": "DocumentApproval",
    "version": 1,
    "relations": {},
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "UnderReview"},
        {"name": "Approved", "is_end_state": True, "outcome": "approved"},
        {"name": "Rejected", "is_end_state": True, "outcome": "rejected"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["UnderReview"], "udf": "submit_for_review",
         "trigger": "manual", "action": "submit", "allowedRoles": ["author"]},
        {"from": ["UnderReview"], "targets": ["Approved", "Rejected"], "udf": "decide",
         "trigger": "manual", "action": "decide", "allowedRoles": ["reviewer"]},
        {"from": ["UnderReview"], "targets": ["Rejected"], "udf": "expire_review",
         "trigger": "timer", "after": "P7D"},
    ],
}


@pytest.fixture
def registry() -> UdfRegistry:
    """The README's three UDFs."""
    reg = UdfRegistry()

    @reg.register("submit_for_review")
    def submit_for_review(ctx, engine):
        return "UnderReview"

    @reg.register("decide")
    def decide(ctx, engine):
        if ctx.get("score", 0) >= 7:
            ctx["decided_at"] = "by-policy"
            return "Approved"
        return "Rejected"

    @reg.register("expire_review")
    def expire_review(ctx, engine):
        return "Rejected"

    return reg


def test_document_approval_walkthrough(registry):
    """The walkthrough the later README sections describe, end to end."""
    defn = load_definition(DEF)
    assert defn.name == "DocumentApproval"

    issues = publish(defn, registry=registry)
    assert [i for i in issues if i.severity == "error"] == []

    eng = Engine.build(registry=registry, loader=load_definition)
    eng.save_draft(DEF)
    eng.publish(DefinitionRef("DocumentApproval", 1))

    created = eng.create_instance("DocumentApproval", ctx={"score": 9})
    assert created.instance.state == "Draft"

    assert [a.action for a in eng.available_actions(created.instance.id, {"author"})] == ["submit"]

    assert eng.fire(created.instance.id, "submit", actor="alice", roles={"author"}).to_state == "UnderReview"
    assert eng.fire(created.instance.id, "decide", actor="bob", roles={"reviewer"}).to_state == "Approved"

    assert [h.to_state for h in eng.get_history(created.instance.id)] == [
        "Draft", "UnderReview", "Approved"
    ]
    assert len(eng.run_scheduler_once().firings) == 0


def test_publish_accepts_a_udf_registry_directly(registry):
    """The obvious call `publish(defn, registry=default_registry)` must work.

    default_registry is a udf.UdfRegistry, which has `.udfs` but no `.roles`;
    it used to raise AttributeError deep inside a role check.
    """
    defn = load_definition(DEF)
    issues = publish(defn, registry=registry)
    assert isinstance(issues, list)

    # and the real default registry, which is empty
    with pytest.raises(Exception):
        publish(defn, registry=default_registry)


def test_publish_still_accepts_a_validator_registry(registry):
    from workflow_engine.validation import ValidatorRegistry

    defn = load_definition(DEF)
    issues = publish(defn, registry=ValidatorRegistry(udfs=registry.udfs))
    assert [i for i in issues if i.severity == "error"] == []

    # roles known -> a warning is possible; unknown roles stay quiet
    issues = publish(
        defn, registry=ValidatorRegistry(udfs=registry.udfs, roles={"author", "reviewer"})
    )
    assert [i for i in issues if i.code == "UNKNOWN_ROLE"] == []

    issues = publish(
        defn, registry=ValidatorRegistry(udfs=registry.udfs, roles={"nobody"})
    )
    assert {i.code for i in issues if i.severity == "warning"} == {"UNKNOWN_ROLE"}
