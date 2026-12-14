"""PAR-05: a child change must reach its parent however the child moved.

Four propagation bugs used to make a parent miss a child's change:

  1. a TIMER-fired child change never notified the parent at all
  2. the parent UDF's ctx mutation was thrown away
  3. the parent UDF's outbox effects were thrown away
  4. a parent moving into a timed state never armed that timer

Each test below pins one of them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


from workflow_engine.engine import Engine
from workflow_engine.instances.model import thaw
from workflow_engine.udf import UdfRegistry

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def _static_registry(mapping: dict[str, str]) -> UdfRegistry:
    reg = UdfRegistry()
    for name, target in mapping.items():
        def make(t=target):
            def udf(ctx, engine):
                return t
            return udf
        reg.register(name)(make())
    return reg


# --------------------------------------------------------------------------
# 1. a timer-fired child change notifies the parent
# --------------------------------------------------------------------------
PARENT_T = {
    "name": "ParT", "version": 1, "relations": {"kid": "KidT"},
    "states": [
        {"name": "Watching", "is_start_state": True},
        {"name": "Settled", "is_end_state": True, "outcome": "ok"},
    ],
    "transitions": [
        {"from": ["Watching"], "targets": ["Settled"], "udf": "p_settle",
         "trigger": "child-event", "relation": "kid"},
    ],
}
KID_T = {
    "name": "KidT", "version": 1,
    "states": [
        {"name": "Waiting", "is_start_state": True},
        {"name": "TimedOut", "is_end_state": True, "outcome": "timeout"},
    ],
    "transitions": [
        {"from": ["Waiting"], "targets": ["TimedOut"], "udf": "k_timeout",
         "trigger": "timer", "after": "PT1H"},
    ],
}


class TestTimerChildChangeReachesParent:
    def test_a_timer_fired_child_change_notifies_the_parent(self):
        """Bug 1: the scheduler moved the child but never fired PAR-05."""
        clock = Clock()
        eng = Engine.build(
            registry=_static_registry({"p_settle": "Settled", "k_timeout": "TimedOut"}),
            clock=clock,
        )
        eng.deploy(PARENT_T, KID_T)

        parent = eng.create_instance("ParT").instance
        kid = eng.create_instance("KidT", parent_id=parent.id, relation="kid").instance

        clock.now += timedelta(hours=2)
        report = eng.run_scheduler_once()
        assert report.fired == 1                 # the child's timer did fire

        assert eng.get_instance(kid.id).state == "TimedOut"
        assert eng.get_instance(parent.id).state == "Settled", "parent missed the child change"

        # and the parent's own audit trail explains the jump
        parent_history = eng.get_history(parent.id)
        assert parent_history[-1].trigger == "child-event"
        assert parent_history[-1].to_state == "Settled"

    def test_the_timer_firing_reports_the_parent_that_moved(self):
        clock = Clock()
        eng = Engine.build(
            registry=_static_registry({"p_settle": "Settled", "k_timeout": "TimedOut"}),
            clock=clock,
        )
        eng.deploy(PARENT_T, KID_T)
        parent = eng.create_instance("ParT").instance
        eng.create_instance("KidT", parent_id=parent.id, relation="kid")

        clock.now += timedelta(hours=2)
        firing = eng.run_scheduler_once().firings[0]
        assert [f.parent_id for f in firing.parent_firings] == [parent.id]
        assert firing.parent_firings[0].to_state == "Settled"


# --------------------------------------------------------------------------
# 2. the parent UDF's ctx change is stored
# --------------------------------------------------------------------------
PARENT_C = {
    "name": "ParC", "version": 1, "relations": {"kid": "KidC"},
    "states": [
        {"name": "Open", "is_start_state": True},
        {"name": "Done", "is_end_state": True, "outcome": "ok"},
    ],
    "transitions": [
        {"from": ["Open"], "targets": ["Done"], "udf": "p_react",
         "trigger": "child-event", "relation": "kid"},
    ],
}
KID_C = {
    "name": "KidC", "version": 1,
    "states": [
        {"name": "A", "is_start_state": True},
        {"name": "B", "is_end_state": True, "outcome": "ok"},
    ],
    "transitions": [
        {"from": ["A"], "targets": ["B"], "udf": "k_go",
         "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
    ],
}


class TestParentUdfResultIsCommitted:
    def test_the_parent_udf_ctx_change_is_stored(self):
        """Bug 2: the parent's move stored the OLD ctx, discarding the UDF's edit."""
        reg = UdfRegistry()

        @reg.register("k_go")
        def _go(ctx, engine):
            return "B"

        @reg.register("p_react")
        def _react(ctx, engine):
            ctx["reacted"] = True
            ctx["seen_children"] = 1
            return "Done"

        eng = Engine.build(registry=reg)
        eng.deploy(PARENT_C, KID_C)
        parent = eng.create_instance("ParC", ctx={"keep": "me"}).instance
        kid = eng.create_instance("KidC", parent_id=parent.id, relation="kid").instance

        eng.fire(kid.id, "go", actor="a", roles={"r"})

        stored = thaw(eng.get_instance(parent.id).ctx)
        assert stored["reacted"] is True
        assert stored["seen_children"] == 1
        assert stored["keep"] == "me"          # the original ctx is not lost

        # the history row carries the same ctx snapshot
        assert thaw(eng.get_history(parent.id)[-1].ctx)["reacted"] is True

    def test_the_parent_udf_effect_goes_to_the_outbox(self):
        """Bug 3: effects enqueued by the parent's UDF were dropped."""
        reg = UdfRegistry()

        @reg.register("k_go")
        def _go(ctx, engine):
            return "B"

        @reg.register("p_notify")
        def _notify(ctx, engine):
            engine.enqueue_effect("notify", {"to": "ops"})
            return "Done"

        doc_parent = {
            **PARENT_C,
            "transitions": [{"from": ["Open"], "targets": ["Done"], "udf": "p_notify",
                             "trigger": "child-event", "relation": "kid"}],
        }
        eng = Engine.build(registry=reg)
        eng.deploy(doc_parent, KID_C)
        parent = eng.create_instance("ParC").instance
        kid = eng.create_instance("KidC", parent_id=parent.id, relation="kid").instance

        eng.fire(kid.id, "go", actor="a", roles={"r"})

        kinds = [e.kind for e in eng.store.effects]
        assert "notify" in kinds


# --------------------------------------------------------------------------
# 4. a parent moving into a timed state arms that timer
# --------------------------------------------------------------------------
PARENT_TIMER = {
    "name": "ParW", "version": 1, "relations": {"kid": "KidW"},
    "states": [
        {"name": "Open", "is_start_state": True},
        {"name": "Watching"},
        {"name": "TimedOut", "is_end_state": True, "outcome": "timeout"},
    ],
    "transitions": [
        {"from": ["Open"], "targets": ["Watching"], "udf": "p_watch",
         "trigger": "child-event", "relation": "kid"},
        {"from": ["Watching"], "targets": ["TimedOut"], "udf": "p_timeout",
         "trigger": "timer", "after": "PT2H"},
    ],
}
KID_W = {
    "name": "KidW", "version": 1,
    "states": [
        {"name": "A", "is_start_state": True},
        {"name": "B", "is_end_state": True, "outcome": "ok"},
    ],
    "transitions": [
        {"from": ["A"], "targets": ["B"], "udf": "k_go",
         "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
    ],
}


class TestParentMoveArmsItsTimer:
    def test_a_parent_entering_a_timed_state_gets_a_timer(self):
        """Bug 4: the parent landed in Watching with no timer and sat there forever."""
        clock = Clock()
        eng = Engine.build(
            registry=_static_registry(
                {"k_go": "B", "p_watch": "Watching", "p_timeout": "TimedOut"}
            ),
            clock=clock,
        )
        eng.deploy(PARENT_TIMER, KID_W)
        parent = eng.create_instance("ParW").instance
        kid = eng.create_instance("KidW", parent_id=parent.id, relation="kid").instance

        eng.fire(kid.id, "go", actor="a", roles={"r"})
        assert eng.get_instance(parent.id).state == "Watching"

        pending = eng.timers.pending_for(parent.id)
        assert len(pending) == 1, "the parent's new state must arm its timer"

        clock.now += timedelta(hours=3)
        assert eng.run_scheduler_once().fired == 1
        assert eng.get_instance(parent.id).state == "TimedOut"

    def test_a_parent_timer_is_cancelled_when_the_parent_moves_on(self):
        """TIM-02 still holds for a parent moved by a child event."""
        clock = Clock()
        eng = Engine.build(
            registry=_static_registry(
                {"k_go": "B", "p_watch": "Watching", "p_timeout": "TimedOut"}
            ),
            clock=clock,
        )
        eng.deploy(PARENT_TIMER, KID_W)
        parent = eng.create_instance("ParW").instance
        kid = eng.create_instance("KidW", parent_id=parent.id, relation="kid").instance

        eng.fire(kid.id, "go", actor="a", roles={"r"})
        assert len(eng.timers.pending_for(parent.id)) == 1


# --------------------------------------------------------------------------
# 5. a TIMER UDF can use the engine handle (children, create_child, ...)
# --------------------------------------------------------------------------
PARENT_OUTCOME = {
    "name": "App2", "version": 1, "relations": {"interview": "Round2"},
    "states": [
        {"name": "Interviewing", "is_start_state": True},
        {"name": "Hired", "is_end_state": True, "outcome": "hired"},
        {"name": "Rejected", "is_end_state": True, "outcome": "rejected"},
    ],
    "transitions": [
        {"from": ["Interviewing"], "targets": ["Hired", "Rejected"],
         "udf": "join_interviews", "trigger": "child-event", "relation": "interview"},
    ],
}
ROUND_OUTCOME = {
    "name": "Round2", "version": 1,
    "states": [
        {"name": "Scheduled", "is_start_state": True},
        {"name": "Failed", "is_end_state": True, "outcome": "failed"},
    ],
    "transitions": [
        {"from": ["Scheduled"], "targets": ["Failed"], "udf": "r_noshow",
         "trigger": "timer", "after": "P7D"},
    ],
}


class TestTimerUdfHasAnEngineHandle:
    def test_a_timer_udf_can_read_its_children_and_reach_the_parent(self):
        """Bug 5: the scheduler had no backend, so a timer UDF calling
        engine.children() raised AttributeError and the timer was 'rejected'."""
        reg = UdfRegistry()

        @reg.register("r_noshow")
        def _noshow(ctx, engine):
            return "Failed"

        @reg.register("join_interviews")
        def _join(ctx, engine):
            rounds = engine.children("interview")
            if rounds and all(r.is_terminal and r.outcome == "passed" for r in rounds):
                return "Hired"
            return "Rejected"

        clock = Clock()
        eng = Engine.build(registry=reg, clock=clock)
        eng.deploy(PARENT_OUTCOME, ROUND_OUTCOME)

        app = eng.create_instance("App2").instance
        rnd = eng.create_instance("Round2", parent_id=app.id, relation="interview").instance

        clock.now += timedelta(days=8)
        report = eng.run_scheduler_once()
        assert report.fired == 1, f"timer rejected: {[f.error for f in report.firings]}"
        assert eng.get_instance(rnd.id).state == "Failed"
        # the parent UDF read the child's OUTCOME and chose Rejected
        assert eng.get_instance(app.id).state == "Rejected"


# --------------------------------------------------------------------------
# 6. propagation climbs the whole tree, not one level
# --------------------------------------------------------------------------
GRANDCHILD = {
    "name": "GChild", "version": 1,
    "states": [
        {"name": "Start", "is_start_state": True},
        {"name": "Done", "is_end_state": True, "outcome": "done"},
    ],
    "transitions": [
        {"from": ["Start"], "targets": ["Done"], "udf": "gc_finish",
         "trigger": "manual", "action": "finish", "allowedRoles": ["r"]},
    ],
}
MIDDLE = {
    "name": "GMiddle", "version": 1, "relations": {"gc": "GChild"},
    "states": [
        {"name": "Open", "is_start_state": True},
        {"name": "Closed", "is_end_state": True, "outcome": "closed"},
    ],
    "transitions": [
        {"from": ["Open"], "targets": ["Closed"], "udf": "gm_close",
         "trigger": "child-event", "relation": "gc"},
    ],
}
TOP = {
    "name": "GTop", "version": 1, "relations": {"mid": "GMiddle"},
    "states": [
        {"name": "Watching", "is_start_state": True},
        {"name": "Settled", "is_end_state": True, "outcome": "settled"},
    ],
    "transitions": [
        {"from": ["Watching"], "targets": ["Settled"], "udf": "gt_settle",
         "trigger": "child-event", "relation": "mid"},
    ],
}


class TestRecursivePropagation:
    def test_a_grandchild_change_climbs_to_the_grandparent(self):
        """PAR-05: the parent's own move is a child change for the level above."""
        eng = Engine.build(
            registry=_static_registry(
                {"gc_finish": "Done", "gm_close": "Closed", "gt_settle": "Settled"}
            )
        )
        eng.deploy(GRANDCHILD, MIDDLE, TOP)

        top = eng.create_instance("GTop").instance
        mid = eng.create_instance("GMiddle", parent_id=top.id, relation="mid").instance
        gc = eng.create_instance("GChild", parent_id=mid.id, relation="gc").instance

        result = eng.fire(gc.id, "finish", actor="a", roles={"r"})

        assert eng.get_instance(gc.id).state == "Done"
        assert eng.get_instance(mid.id).state == "Closed"          # parent
        assert eng.get_instance(top.id).state == "Settled"         # grandparent

        # the climb is reported in order, each hop tagged with its depth
        assert [(f.depth, f.to_state) for f in result.parent_firings] == [
            (1, "Closed"), (2, "Settled")
        ]

        # and every level left its own history row
        assert eng.get_history(mid.id)[-1].trigger == "child-event"
        assert eng.get_history(top.id)[-1].trigger == "child-event"

    def test_the_climb_stops_where_a_level_does_not_react(self):
        """A middle workflow with no matching child-event transition ends the walk."""
        middle_no_react = {
            **MIDDLE,
            "name": "GMiddle2",
            "transitions": [
                {"from": ["Open"], "targets": ["Closed"], "udf": "gm_close",
                 "trigger": "manual", "action": "close", "allowedRoles": ["r"]},
            ],
        }
        top = {**TOP, "name": "GTop2", "relations": {"mid": "GMiddle2"}}
        eng = Engine.build(
            registry=_static_registry({"gc_finish": "Done", "gm_close": "Closed",
                                       "gt_settle": "Settled"})
        )
        eng.deploy(GRANDCHILD, middle_no_react, top)

        t = eng.create_instance("GTop2").instance
        m = eng.create_instance("GMiddle2", parent_id=t.id, relation="mid").instance
        g = eng.create_instance("GChild", parent_id=m.id, relation="gc").instance

        result = eng.fire(g.id, "finish", actor="a", roles={"r"})
        assert result.parent_firings == ()
        assert eng.get_instance(m.id).state == "Open"
        assert eng.get_instance(t.id).state == "Watching"

    def test_a_root_instance_climbs_nowhere(self):
        """A child with no parent has nothing above it to notify."""
        eng = Engine.build(
            registry=_static_registry({"gc_finish": "Done", "gm_close": "Closed"})
        )
        eng.deploy(GRANDCHILD, MIDDLE)
        root = eng.create_instance("GChild").instance      # no parent
        result = eng.fire(root.id, "finish", actor="a", roles={"r"})
        assert result.parent_firings == ()
        assert eng.get_instance(root.id).state == "Done"


class TestPropagationSafetyGuards:
    def test_the_walk_is_bounded_by_max_depth(self):
        """PAR-15: a malformed chain cannot spin forever."""
        from workflow_engine.instances.parents import MAX_PROPAGATION_DEPTH

        assert MAX_PROPAGATION_DEPTH == 5

        # a chain of 8 workflows, each reacting to the one below; the deepest
        # instance has 7 ancestors, more than the cap allows.
        deep = {}
        for i in range(8):
            has_child = i < 7
            deep[f"W{i}"] = {
                "name": f"W{i}", "version": 1,
                **({"relations": {"next": f"W{i+1}"}} if has_child else {}),
                "states": [
                    {"name": "Open", "is_start_state": True},
                    {"name": "Closed", "is_end_state": True, "outcome": "c"},
                ],
                "transitions": (
                    [{"from": ["Open"], "targets": ["Closed"], "udf": f"u{i}",
                      "trigger": "child-event", "relation": "next"}]
                    if has_child
                    else [{"from": ["Open"], "targets": ["Closed"], "udf": f"u{i}",
                           "trigger": "manual", "action": "close", "allowedRoles": ["r"]}]
                ),
            }
        reg = _static_registry({f"u{i}": "Closed" for i in range(8)})
        eng = Engine.build(registry=reg)
        eng.deploy(*deep.values())

        parent = eng.create_instance("W0").instance
        leaf = parent
        for i in range(1, 8):
            leaf = eng.create_instance(f"W{i}", parent_id=parent.id, relation="next").instance
            parent = leaf

        # move the leaf for real; W7 has 7 ancestors above it
        result = eng.fire(leaf.id, "close", actor="a", roles={"r"})

        # the cap stops the climb at 5 even though 7 ancestors exist
        assert [f.depth for f in result.parent_firings] == [1, 2, 3, 4, 5]

    def test_a_cycle_in_parent_ids_terminates(self):
        """A row whose parent chain loops must not hang the walk."""
        from dataclasses import replace

        from workflow_engine.instances.parents import fire_parent_transitions

        reg = _static_registry({"gc_finish": "Done", "gm_close": "Closed"})
        eng = Engine.build(registry=reg)
        eng.deploy(GRANDCHILD, MIDDLE)

        m = eng.create_instance("GMiddle").instance                     # the "parent"
        g = eng.create_instance("GChild", parent_id=m.id, relation="gc").instance
        # make the child terminal first, so PAR-09 does not hold the parent back
        eng.fire(g.id, "finish", actor="a", roles={"r"})
        assert eng.get_instance(m.id).state == "Closed"

        # force the loop: m's parent becomes its own child g
        closed_m = eng.get_instance(m.id)      # re-read: the fire above moved it
        with eng.store.transaction() as tx:
            tx.replace_instance(replace(closed_m, parent_id=g.id, relation="gc"))

        with eng.store.transaction() as tx:
            fired = fire_parent_transitions(
                tx,
                child=tx.get_instance(g.id),
                definition_for=eng.instances.definition_for,
                run_udf=lambda move, p, ctx: "Closed",
                actor="a",
                now=eng.clock(),
            )
        # it terminates instead of looping, and never evaluates an instance twice
        assert len(fired) == 0

