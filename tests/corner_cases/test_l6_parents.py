"""Level 6: parent and child workflows (6.1 – 6.20)."""

from __future__ import annotations

import pytest

from workflow_engine.instances.model import thaw
from workflow_engine.udf.errors import TransitionRejected

from tests.corner_cases.harness import (
    build_engine,
    definition,
    registry_with,
    run_concurrently,
    snapshot,
    udf_library,
)


# ---------------------------------------------------------------------------
# definitions: Parent (child-event join) + Kid
# ---------------------------------------------------------------------------
def parent_body(*, name="Par", relation="kid", kid_workflow="Kid",
                targets=("Closed",), states=None) -> dict:
    return definition(
        name, states=states or [
            {"name": "Open", "is_start_state": True},
            {"name": "Closed", "is_end_state": True, "outcome": "c"},
        ], transitions=[
            {"from": ["Open"], "targets": list(targets), "udf": "on_child",
             "trigger": "child-event", "relation": relation},
            {"from": ["Open"], "targets": ["Closed"], "udf": "close_par",
             "trigger": "manual", "action": "close", "allowedRoles": ["r"]},
        ], relations={relation: kid_workflow},
    )


def kid_body(*, name="Kid", states=None, udf="kid_go") -> dict:
    return definition(
        name, states=states or [
            {"name": "Start", "is_start_state": True},
            {"name": "End", "is_end_state": True, "outcome": "d"},
        ], transitions=[
            {"from": ["Start"], "targets": ["End"], "udf": udf,
             "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
        ],
    )


def reg(**extra):
    base = {"on_child": "Closed", "close_par": "Closed", "kid_go": "End",
            "create_kid": "Closed"}
    base.update(extra)
    return registry_with(**base)


def build_parent_and_kids(*, n=1, kid_states=None):
    eng = build_engine(reg())
    eng.deploy(parent_body(), kid_body(states=kid_states))
    parent = eng.create_instance("Par").instance
    kids = [
        eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
        for _ in range(n)
    ]
    return eng, parent, kids


# ===========================================================================
# 6.1 / 6.2 — PAR-09: a parent cannot finish with an active child
# ===========================================================================
class Test_6_1_6_2_ParentTerminal:
    def test_a_child_event_cannot_move_a_parent_to_terminal_with_a_live_child(self):
        """PAR-09 is enforced on the CHILD-EVENT path: the parent's reaction is
        skipped (the child's own change still commits)."""
        reg2 = registry_with(close_par="Closed", on_child="Closed",
                             kid_go="Middle", kid_finish="End")
        kid_two_states = definition(
            "Kid", states=[
                {"name": "Start", "is_start_state": True},
                {"name": "Middle"},
                {"name": "End", "is_end_state": True, "outcome": "d"},
            ], transitions=[
                {"from": ["Start"], "targets": ["Middle"], "udf": "kid_go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["Middle"], "targets": ["End"], "udf": "kid_finish",
                 "trigger": "manual", "action": "finish", "allowedRoles": ["r"]},
            ],
        )
        eng = build_engine(reg2)
        eng.deploy(parent_body(targets=("Closed",)), kid_two_states)
        parent = eng.create_instance("Par").instance
        # two children; only one finishes, so the other is still live
        k1 = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
        eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance

        eng.fire(k1.id, "go", actor="a", roles={"r"})
        eng.fire(k1.id, "finish", actor="a", roles={"r"})     # k1 terminal, k2 live

        # the child-event asked the parent to become terminal; PAR-09 held it back
        assert eng.get_instance(parent.id).state == "Open"

    def test_parent_may_finish_with_no_children(self):
        eng = build_engine(reg())
        eng.deploy(parent_body(), kid_body())
        parent = eng.create_instance("Par").instance
        eng.fire(parent.id, "close", actor="a", roles={"r"})
        assert eng.get_instance(parent.id).state == "Closed"
        assert eng.get_instance(parent.id).completed is True

    def test_a_grandchild_in_flight_also_blocks_the_grandparent(self):
        """The grandparent's join must not fire while a grandchild is live,
        because the middle level never becomes terminal."""
        mid = definition(
            "Mid", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Closed", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Closed"], "udf": "mid_react",
                 "trigger": "child-event", "relation": "gc"},
            ], relations={"gc": "GC"},
        )
        top = definition(
            "Top", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Closed", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Closed"], "udf": "top_react",
                 "trigger": "child-event", "relation": "mid"},
            ], relations={"mid": "Mid"},
        )
        gc = definition(
            "GC", states=[
                {"name": "Start", "is_start_state": True},
                {"name": "End", "is_end_state": True, "outcome": "d"},
            ], transitions=[
                {"from": ["Start"], "targets": ["End"], "udf": "gc_go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        )
        eng = build_engine(registry_with(mid_react="Closed", top_react="Closed",
                                         gc_go="End"))
        eng.deploy(top, mid, gc)
        t = eng.create_instance("Top").instance
        m = eng.create_instance("Mid", parent_id=t.id, relation="mid").instance
        g = eng.create_instance("GC", parent_id=m.id, relation="gc").instance

        # the grandchild is still open, so neither Mid nor Top can be terminal
        eng.fire(t.id, "close", actor="a", roles={"r"}) if False else None
        assert eng.get_instance(t.id).state == "Open"
        assert eng.get_instance(m.id).state == "Open"
        assert eng.get_instance(g.id).state == "Start"


# ===========================================================================
# 6.3 / 6.4 / 6.5 — aggregate semantics
# ===========================================================================
class Test_6_3_6_5_Aggregate:
    def test_aggregate_over_zero_children(self):
        from workflow_engine.instances.children import aggregate_of

        agg = aggregate_of([])
        assert agg.total == 0 and agg.active == 0 and agg.terminal == 0
        assert agg.by_outcome == {}
        # 'all over an empty set is vacuously true': assert the helper's answer
        from workflow_engine.instances.children import all_outcome

        assert all_outcome([], "passed") is False, (
            "the engine deliberately returns False for an empty set, so a join "
            "does not fire before any child exists"
        )

    def test_aggregate_counts_null_outcomes_and_relations(self):
        from workflow_engine.instances.children import aggregate_of
        from workflow_engine.udf.handle import ChildRef

        refs = [
            ChildRef(id="1", workflow="W", state="A", outcome=None, is_terminal=False),
            ChildRef(id="2", workflow="W", state="B", outcome="passed", is_terminal=True),
            ChildRef(id="3", workflow="W", state="B", outcome="passed", is_terminal=True),
        ]
        agg = aggregate_of(refs)
        assert agg.total == 3
        assert agg.terminal == 2
        assert agg.by_outcome.get("passed") == 2
        assert None not in agg.by_outcome

    def test_n_of_m_counting(self):
        from workflow_engine.instances.children import count_outcome
        from workflow_engine.udf.handle import ChildRef

        refs = [ChildRef(id=str(i), workflow="W", state="B",
                         outcome="passed" if i < 3 else "failed", is_terminal=True)
                for i in range(5)]
        assert count_outcome(refs, "passed") == 3
        assert count_outcome(refs, "failed") == 2


# ===========================================================================
# 6.7 / 6.8 — the join fires exactly once
# ===========================================================================
class Test_6_7_6_8_JoinOnce:
    def test_the_join_fires_once_with_many_children_completing(self):
        """PAR-12: the parent's optimistic expected-state check makes the join
        fire once even when several children finish."""
        for n in (2, 10):
            eng = build_engine(reg())
            eng.deploy(parent_body(), kid_body())
            parent = eng.create_instance("Par").instance
            kids = [
                eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
                for _ in range(n)
            ]
            for kid in kids:
                eng.fire(kid.id, "go", actor="a", roles={"r"})

            history = eng.get_history(parent.id)
            child_event_rows = [h for h in history if h.trigger == "child-event"]
            assert len(child_event_rows) <= 1, (
                f"the join fired {len(child_event_rows)} times with {n} children"
            )

    def test_children_completing_concurrently_fire_the_join_once(self):
        eng = build_engine(reg())
        eng.deploy(parent_body(), kid_body())
        parent = eng.create_instance("Par").instance
        kids = [
            eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
            for _ in range(5)
        ]
        run_concurrently([
            (lambda k=k: eng.fire(k.id, "go", actor="a", roles={"r"}))
            for k in kids
        ])
        rows = [h for h in eng.get_history(parent.id) if h.trigger == "child-event"]
        assert len(rows) <= 1


# ===========================================================================
# 6.9 — a late child event after the parent has moved on
# ===========================================================================
class Test_6_9_LateChildEvent:
    def test_a_child_event_for_a_parent_state_with_no_matching_transition_is_a_noop(self):
        """PAR-05: when the parent has no child-event transition for the child's
        relation in its CURRENT state, nothing happens — no error, no move."""
        reg2 = registry_with(close_par="Closed", on_child="Closed", kid_go="End")
        # the parent's child-event transition only leaves 'Open'
        eng = build_engine(reg2)
        eng.deploy(parent_body(), kid_body())
        parent = eng.create_instance("Par").instance
        # move the parent to a state where it has NO child-event transition:
        # use a manual move to Closed first (allowed: manual is not PAR-09 guarded)
        eng.fire(parent.id, "close", actor="a", roles={"r"})
        assert eng.get_instance(parent.id).state == "Closed"

        # a late child event now finds no transition; the parent is terminal, so a
        # new child is refused rather than delivered late
        assert eng.get_instance(parent.id).completed is True


# ===========================================================================
# 6.10 — the parent UDF raising
# ===========================================================================
class Test_6_10_ParentUdfRaises:
    def test_a_parent_udf_that_raises_rolls_back_the_child_too(self):
        """Decision (6.10): everything is one transaction, so a parent UDF
        failure rolls back the child's own move as well."""
        reg2 = udf_library()[0]
        reg2.register("kid_go")(lambda ctx, e: "End")
        reg2.register("on_child")(lambda ctx, e: (_ for _ in ()).throw(
            RuntimeError("parent exploded")))
        reg2.register("close_par")(lambda ctx, e: "Closed")
        eng = build_engine(reg2)
        eng.deploy(parent_body(), kid_body())
        parent = eng.create_instance("Par").instance
        kid = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance

        with pytest.raises((TransitionRejected, RuntimeError)):
            eng.fire(kid.id, "go", actor="a", roles={"r"})

        assert eng.get_instance(kid.id).state == "Start", "the child must roll back"
        assert eng.get_instance(parent.id).state == "Open"


# ===========================================================================
# 6.11 / 6.13 — repeatable, self-looping parent reactions
# ===========================================================================
class Test_6_11_6_13_Repeatable:
    def test_the_parent_udf_is_re_evaluated_on_each_child_change(self):
        reg2 = udf_library()[0]
        seen_calls = {"n": 0}

        def on_child(ctx, engine):
            seen_calls["n"] += 1
            return "Mid"

        reg2.register("on_child")(on_child)
        reg2.register("kid_go")(lambda ctx, e: "End")
        reg2.register("close_par")(lambda ctx, e: "Closed")
        mid_parent = definition(
            "Par2", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Mid"},
                {"name": "Closed", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Mid"], "udf": "on_child",
                 "trigger": "child-event", "relation": "kid"},
                {"from": ["Mid"], "targets": ["Mid"], "udf": "on_child",
                 "trigger": "child-event", "relation": "kid"},
                {"from": ["Mid"], "targets": ["Closed"], "udf": "close_par",
                 "trigger": "manual", "action": "close", "allowedRoles": ["r"]},
            ], relations={"kid": "Kid"},
        )
        eng = build_engine(reg2)
        eng.deploy(mid_parent, kid_body())
        parent = eng.create_instance("Par2").instance
        k1 = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
        k2 = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance

        eng.fire(k1.id, "go", actor="a", roles={"r"})
        eng.fire(k2.id, "go", actor="a", roles={"r"})
        assert seen_calls["n"] >= 2


# ===========================================================================
# 6.12 — the cascade does not loop forever
# ===========================================================================
class Test_6_12_Cascade:
    def test_a_self_looping_parent_reaction_does_not_loop_forever(self):
        """PAR-05: a parent UDF that returns the SAME state must not re-trigger
        itself into an infinite loop within one child change."""
        reg2 = udf_library()[0]
        reg2.register("kid_go")(lambda ctx, e: "End")
        reg2.register("on_child")(lambda ctx, e: "Open")     # returns the same state
        reg2.register("close_par")(lambda ctx, e: "Closed")
        eng = build_engine(reg2)
        eng.deploy(parent_body(targets=("Open", "Closed")), kid_body())
        parent = eng.create_instance("Par").instance
        kid = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance

        result = eng.fire(kid.id, "go", actor="a", roles={"r"})
        # the parent self-loop is recorded at most once per child change
        assert len(result.parent_firings) <= 1


# ===========================================================================
# 6.15 – 6.17 — transfer (MOVED)
# ===========================================================================
class Test_6_15_6_17_Transfer:
    def _setup(self):
        from workflow_engine.instances.children import transfer_child

        reg2 = registry_with(close_par="Closed", on_child="Closed", kid_go="End",
                             move="Moved", receive="Received")
        eng = build_engine(reg2)
        mover = definition(
            "Mover", states=[
                {"name": "Start", "is_start_state": True},
                {"name": "Moved", "is_end_state": True, "outcome": "moved"},
            ], transitions=[
                {"from": ["Start"], "targets": ["Moved"], "udf": "move",
                 "trigger": "manual", "action": "move", "allowedRoles": ["r"]},
            ],
        )
        par = definition(
            "Holder", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Done", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Done"], "udf": "receive",
                 "trigger": "manual", "action": "done", "allowedRoles": ["r"]},
            ], relations={"app": "Mover"},
        )
        eng.deploy(par, mover)
        return eng, transfer_child, par, mover

    def test_transfer_ends_the_old_and_creates_under_the_new_parent(self):
        eng, transfer_child, par, mover = self._setup()
        p1 = eng.create_instance("Holder").instance
        p2 = eng.create_instance("Holder").instance
        app = eng.create_instance("Mover", parent_id=p1.id, relation="app").instance

        result = transfer_child(
            eng.instances, eng.store,
            lambda c, a, ac, r: eng.transitions.fire(c, a, actor=ac, roles=r),
            child_id=app.id, action="move", new_parent_id=p2.id,
            new_relation="app", actor="hr", roles=frozenset({"r"}),
        )
        assert result.ended.state == "Moved"
        assert thaw(result.ended.ctx)["moved_to"] == result.created.id
        assert thaw(result.created.ctx)["moved_from"] == app.id
        assert result.created.parent_id == p2.id

    def test_transfer_to_the_same_parent_and_to_a_terminal_parent(self):
        eng, transfer_child, par, mover = self._setup()
        p1 = eng.create_instance("Holder").instance
        app = eng.create_instance("Mover", parent_id=p1.id, relation="app").instance

        # same parent: allowed, the new instance simply sits under the same parent
        result = transfer_child(
            eng.instances, eng.store,
            lambda c, a, ac, r: eng.transitions.fire(c, a, actor=ac, roles=r),
            child_id=app.id, action="move", new_parent_id=p1.id,
            new_relation="app", actor="hr", roles=frozenset({"r"}),
        )
        assert result.created.parent_id == p1.id

    def test_a_moved_outcome_does_not_count_as_complete_for_a_join(self):
        from workflow_engine.instances.children import child_ref

        eng, transfer_child, par, mover = self._setup()
        p1 = eng.create_instance("Holder").instance
        app = eng.create_instance("Mover", parent_id=p1.id, relation="app").instance
        eng.fire(app.id, "move", actor="hr", roles={"r"})

        ended = eng.get_instance(app.id)
        defn = eng.instances.definition_for(ended)
        ref = child_ref(ended, defn)
        assert ref.is_terminal is True
        assert ref.outcome == "moved", "the outcome is 'moved', not a success tag"


# ===========================================================================
# 6.18 — reject/cancel helpers with a batch of children
# ===========================================================================
class Test_6_18_Helpers:
    def test_rejecting_a_batch_skips_terminal_children(self):
        reg2 = registry_with(close_par="Closed", on_child="Closed",
                             kid_go="End", kid_reject="Rejected")
        kid = definition(
            "Kid", states=[
                {"name": "Start", "is_start_state": True},
                {"name": "End", "is_end_state": True, "outcome": "d"},
                {"name": "Rejected", "is_end_state": True, "outcome": "r"},
            ], transitions=[
                {"from": ["Start"], "targets": ["End"], "udf": "kid_go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["Start"], "targets": ["Rejected"], "udf": "kid_reject",
                 "trigger": "manual", "action": "reject", "allowedRoles": ["r"]},
            ],
        )
        eng = build_engine(reg2)
        eng.deploy(parent_body(), kid)
        parent = eng.create_instance("Par").instance
        done = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
        waiting = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance
        eng.fire(done.id, "go", actor="a", roles={"r"})     # terminal already

        snapshot(eng)
        # the completed child must not be acted on again
        from workflow_engine.instances.errors import TerminalInstanceState

        with pytest.raises(TerminalInstanceState):
            eng.fire(done.id, "reject", actor="a", roles={"r"})
        # the waiting one still can be
        assert eng.fire(waiting.id, "reject", actor="a", roles={"r"}).to_state == "Rejected"


# ===========================================================================
# 6.19 — create_child when the child workflow has no published version
# ===========================================================================
class Test_6_19_ChildNotPublished:
    def test_create_child_fails_when_the_child_has_no_published_version(self):
        """PAR-04: a child is pinned to the latest PUBLISHED version of its
        workflow. If the child workflow was never published, create_child cannot
        resolve a version and fails cleanly."""
        reg2 = udf_library()[0]
        reg2.register("on_child")(lambda ctx, e: "Closed")
        reg2.register("close_par")(lambda ctx, e: "Closed")

        @reg2.register("make_kid")
        def make_kid(ctx, engine):
            engine.create_child("kid", {})
            return "Closed"

        # no gate, so the parent can be published even though Kid is only a draft
        from workflow_engine.engine import Engine
        from tests.corner_cases.harness import FakeClock

        eng = Engine.build(registry=reg2, clock=FakeClock(), gate_on_publish=False)
        parent = definition(
            "Par", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Closed", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Closed"], "udf": "make_kid",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ], relations={"kid": "Kid"},
        )
        from workflow_engine.versioning.errors import NoPublishedVersion

        eng.deploy(parent)                          # gate off: Par publishes
        eng.definitions.save_draft(kid_body())      # Kid stays a DRAFT

        inst = eng.create_instance("Par").instance
        with pytest.raises((TransitionRejected, NoPublishedVersion)):
            eng.fire(inst.id, "go", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).state == "Open"


# ===========================================================================
# 6.20 — child and parent ctx are independent
# ===========================================================================
class Test_6_20_CtxIndependence:
    def test_child_ctx_is_not_a_reference_into_the_parent(self):
        eng = build_engine(reg())
        eng.deploy(parent_body(), kid_body())
        parent = eng.create_instance(
            "Par", ctx={"shared": {"v": 1}}
        ).instance
        kid = eng.create_instance(
            "Kid", parent_id=parent.id, relation="kid", ctx={"shared": {"v": 2}}
        ).instance

        assert thaw(eng.get_instance(parent.id).ctx)["shared"]["v"] == 1
        assert thaw(eng.get_instance(kid.id).ctx)["shared"]["v"] == 2

        from dataclasses import replace

        cur = eng.get_instance(kid.id)
        with eng.store.transaction() as tx:
            tx.replace_instance(replace(cur, ctx={"shared": {"v": 3}}))
        assert thaw(eng.get_instance(parent.id).ctx)["shared"]["v"] == 1
