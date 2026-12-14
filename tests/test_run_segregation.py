"""SEC-06: two runs of the same workflow must not blend into one pile.

The problem this solves, in the words that prompted it:

    "if i ran the example 1 and next again i ran example 1 and some fail,
     then i will have only time but not any other identification"

Before: instances from two executions differed only by `created_at`, history rows
carried no run at all, and there was no field to filter on. Now every row a run
produces carries its `run_id`, and a report can read exactly one run.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from workflow_engine.engine import Engine
from workflow_engine.instances.errors import InvalidInstance
from workflow_engine.instances.model import HistoryEntry, Instance
from workflow_engine.instances.store import InstanceFilter
from workflow_engine.udf import UdfRegistry

EXAMPLES = Path(__file__).parent.parent / "examples"

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def _registry() -> UdfRegistry:
    reg = UdfRegistry()
    for name, target in (
        ("d_submit", "Review"),
        ("d_approve", "Done"),
    ):
        def make(t=target):
            def udf(ctx, engine):
                return t
            return udf
        reg.register(name)(make())

    @reg.register("screen")
    def screen(ctx, engine):
        if ctx.get("score", 0) < 50:
            from workflow_engine.udf.errors import Reject
            raise Reject("score too low")
        return "Interviewing"

    return reg


DOC = {
    "name": "RunDoc", "version": 1,
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Done", "is_end_state": True, "outcome": "ok"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "d_submit",
         "trigger": "manual", "action": "submit", "allowedRoles": ["author"]},
        {"from": ["Review"], "targets": ["Done"], "udf": "d_approve",
         "trigger": "manual", "action": "approve", "allowedRoles": ["reviewer"]},
    ],
}

PARENT = {
    "name": "RunReq", "version": 1, "relations": {"application": "RunApp"},
    "states": [{"name": "Open", "is_start_state": True},
               {"name": "Closed", "is_end_state": True, "outcome": "c"}],
    "transitions": [
        {"from": ["Open"], "targets": ["Closed"], "udf": "close_req",
         "trigger": "child-event", "relation": "application"},
    ],
}
CHILD = {
    "name": "RunApp", "version": 1,
    "states": [{"name": "Screening", "is_start_state": True},
               {"name": "Interviewing"},
               {"name": "Closed", "is_end_state": True, "outcome": "c"}],
    "transitions": [
        {"from": ["Screening"], "targets": ["Interviewing"], "udf": "screen",
         "trigger": "manual", "action": "pass", "allowedRoles": ["recruiter"]},
        {"from": ["Interviewing"], "targets": ["Closed"], "udf": "close_app",
         "trigger": "manual", "action": "close", "allowedRoles": ["recruiter"]},
    ],
}


def _registry2() -> UdfRegistry:
    reg = _registry()
    reg.register("close_req")(lambda ctx, engine: "Closed")
    reg.register("close_app")(lambda ctx, engine: "Closed")
    return reg


@pytest.fixture
def eng():
    clock = Clock()
    e = Engine.build(registry=_registry2(), clock=clock)
    e.deploy(DOC)
    e._test_clock = clock
    return e


# --------------------------------------------------------------------------
class TestRunScoping:
    def test_two_runs_are_two_separate_piles(self, eng):
        clock = eng._test_clock
        a = eng.create_instance("RunDoc", run_id="run-a").instance
        clock.now += timedelta(minutes=5)
        b = eng.create_instance("RunDoc", run_id="run-b").instance

        assert eng.list_instances().total == 2
        assert [i.id for i in eng.list_instances(run_id="run-a")] == [a.id]
        assert [i.id for i in eng.list_instances(run_id="run-b")] == [b.id]
        assert eng.list_instances(run_id="run-missing").total == 0

    def test_the_run_is_durable_across_state_changes(self, eng):
        inst = eng.create_instance("RunDoc", run_id="run-x").instance
        eng.fire(inst.id, "submit", actor="a", roles={"author"})
        eng.fire(inst.id, "approve", actor="b", roles={"reviewer"})
        moved = eng.get_instance(inst.id)
        assert moved.state == "Done"
        assert moved.run_id == "run-x", "a move must not drop the run"

    def test_history_rows_carry_the_run(self, eng):
        inst = eng.create_instance("RunDoc", run_id="run-h").instance
        eng.fire(inst.id, "submit", actor="a", roles={"author"})

        rows = eng.get_history(inst.id)
        assert [h.run_id for h in rows] == ["run-h", "run-h"]
        assert [h.run_id for h in eng.list_history(run_id="run-h")] == ["run-h", "run-h"]

    def test_an_unscoped_create_still_works(self, eng):
        inst = eng.create_instance("RunDoc").instance
        assert inst.run_id is None
        assert eng.list_instances(run_id="anything").total == 0

    def test_list_runs_reports_every_run_newest_first(self, eng):
        clock = eng._test_clock
        eng.create_instance("RunDoc", run_id="first").instance
        clock.now += timedelta(minutes=1)
        eng.create_instance("RunDoc", run_id="second").instance
        assert eng.list_runs() == ["second", "first"]

    def test_history_of_one_run_is_the_whole_run_across_instances(self, eng):
        """The report case: every transition in a run, not one instance's trail."""
        a = eng.create_instance("RunDoc", run_id="multi").instance
        b = eng.create_instance("RunDoc", run_id="multi").instance
        eng.fire(a.id, "submit", actor="x", roles={"author"})
        eng.fire(b.id, "submit", actor="y", roles={"author"})

        rows = eng.list_history(run_id="multi")
        assert len(rows) == 4                     # 2 creates + 2 submits
        assert {h.actor for h in rows} == {"system", "x", "y"}
        assert all(h.run_id == "multi" for h in rows)


# --------------------------------------------------------------------------
class TestChildInheritsTheRun:
    def test_a_child_belongs_to_its_parents_run(self):
        clock = Clock()
        eng = Engine.build(registry=_registry2(), clock=clock)
        eng.deploy(PARENT, CHILD)

        parent = eng.create_instance("RunReq", run_id="tree-1").instance
        child = eng.create_instance(
            "RunApp", parent_id=parent.id, relation="application"
        ).instance

        assert child.run_id == "tree-1", "a child must inherit the parent's run"
        assert eng.list_instances(run_id="tree-1").total == 2

    def test_a_child_may_be_given_its_own_run_explicitly(self):
        eng = Engine.build(registry=_registry2(), clock=Clock())
        eng.deploy(PARENT, CHILD)
        parent = eng.create_instance("RunReq", run_id="tree-1").instance
        child = eng.create_instance(
            "RunApp", parent_id=parent.id, relation="application", run_id="tree-2"
        ).instance
        assert child.run_id == "tree-2"

    def test_a_parent_reaction_stays_in_the_parents_run(self):
        eng = Engine.build(registry=_registry2(), clock=Clock())
        eng.deploy(PARENT, CHILD)
        parent = eng.create_instance("RunReq", run_id="tree-3").instance
        child = eng.create_instance(
            "RunApp", parent_id=parent.id, relation="application",
            ctx={"score": 90}, run_id="tree-3",
        ).instance

        eng.fire(child.id, "pass", actor="r", roles={"recruiter"})
        eng.fire(child.id, "close", actor="r", roles={"recruiter"})

        assert eng.get_instance(parent.id).state == "Closed"
        parent_rows = eng.get_history(parent.id)
        assert all(h.run_id == "tree-3" for h in parent_rows), [h.run_id for h in parent_rows]
        assert [h.trigger for h in parent_rows] == ["create", "child-event"]


# --------------------------------------------------------------------------
class TestFailuresAreAttributable:
    def test_a_failed_attempt_carries_the_run(self, eng):
        from workflow_engine.udf.errors import TransitionRejected

        eng.create_instance("RunDoc", run_id="fail-run").instance
        # a UDF that refuses: submit with no title is not this doc's UDF, so use
        # the child workflow's screener which rejects a low score
        eng.deploy(PARENT, CHILD)
        req = eng.create_instance("RunReq", run_id="fail-run").instance
        child = eng.create_instance(
            "RunApp", parent_id=req.id, relation="application",
            ctx={"score": 10}, run_id="fail-run",
        ).instance
        with pytest.raises(TransitionRejected):
            eng.fire(child.id, "pass", actor="r", roles={"recruiter"})

        failures = eng.list_failed_attempts(run_id="fail-run")
        assert len(failures) == 1
        assert failures[0].instance_id == child.id
        assert failures[0].run_id == "fail-run"
        # and the clean run is not polluted by it
        assert eng.list_failed_attempts(run_id="some-other-run") == []


# --------------------------------------------------------------------------
class TestRunIdValidation:
    @pytest.mark.parametrize("bad", ["", " has space", "-starts-with-dash", "x" * 200])
    def test_an_invalid_run_id_is_refused(self, eng, bad):
        with pytest.raises(InvalidInstance):
            eng.create_instance("RunDoc", run_id=bad)

    def test_a_reasonable_run_id_is_accepted(self, eng):
        for ok in ("run-1", "2026-01-01T09:00", "tenant_a.batch:7"):
            inst = eng.create_instance("RunDoc", run_id=ok).instance
            assert inst.run_id == ok


# --------------------------------------------------------------------------
class TestContractAdditions:
    """The store port gained run scoping; prove the in-memory adapter honours it."""

    def test_filter_and_list_history_by_run(self):
        from workflow_engine.instances.memory import InMemoryInstanceStore

        store = InMemoryInstanceStore()

        def make(iid, run_id, minute):
            at = T0 + timedelta(minutes=minute)
            inst = Instance(
                id=iid, workflow="W", workflow_version=1, state="A",
                ctx={}, state_entered_at=at, created_at=at, updated_at=at,
                run_id=run_id,
            )
            store.insert_instance(inst, history=HistoryEntry(
                instance_id=iid, from_state=None, to_state="A", trigger="create",
                actor="t", ctx={}, at=at, run_id=run_id,
            ))
            return inst

        make("a", "r1", 0)
        make("b", "r1", 1)
        make("c", "r2", 2)

        assert [i.id for i in store.list_instances(InstanceFilter(run_id="r1"))] == ["a", "b"]
        assert [h.instance_id for h in store.list_history(run_id="r1")] == ["a", "b"]
        assert len(store.list_history(run_id="r2")) == 1
        assert len(store.list_history()) == 3
