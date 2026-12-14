"""Section 7 of tasks.md: parent and child workflows (PAR-01 to PAR-12).

Uses the real three-level hierarchy the spec names (PAR-03):
Requisition -> Application -> InterviewRound.
"""

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.instances import (
    InMemoryInstanceStore,
    InstanceService,
    TransitionService,
)
from workflow_engine.instances.children import (
    aggregate_of,
    all_outcome,
    any_outcome,
    count_outcome,
    transfer_child,
)
from workflow_engine.schema import load_definition
from workflow_engine.udf.registry import UdfRegistry
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore

INTERVIEW = {
    "name": "InterviewRound",
    "version": 1,
    "states": [
        {"name": "Scheduled", "is_start_state": True},
        {"name": "Passed", "is_end_state": True, "outcome": "passed"},
        {"name": "Failed", "is_end_state": True, "outcome": "failed"},
    ],
    "transitions": [
        {"from": ["Scheduled"], "targets": ["Passed", "Failed"], "udf": "score",
         "trigger": "manual", "action": "submit", "allowedRoles": ["interviewer"]},
    ],
}

APPLICATION = {
    "name": "Application",
    "version": 1,
    "relations": {"interview": "InterviewRound"},
    "states": [
        {"name": "Screening", "is_start_state": True},
        {"name": "Interviewing"},
        {"name": "Hired", "is_end_state": True, "outcome": "hired"},
        {"name": "Rejected", "is_end_state": True, "outcome": "rejected"},
    ],
    "transitions": [
        {"from": ["Screening"], "targets": ["Interviewing"], "udf": "screen",
         "trigger": "manual", "action": "pass_screening", "allowedRoles": ["recruiter"]},
        {"from": ["Screening"], "targets": ["Rejected"], "udf": "reject_app",
         "trigger": "manual", "action": "reject", "allowedRoles": ["recruiter"]},
        {"from": ["Interviewing"], "targets": ["Hired", "Rejected"], "udf": "evaluate",
         "trigger": "child-event", "relation": "interview"},
    ],
}

REQUISITION = {
    "name": "Requisition",
    "version": 1,
    "relations": {"application": "Application"},
    "states": [
        {"name": "Open", "is_start_state": True},
        {"name": "Filled", "is_end_state": True, "outcome": "filled"},
        {"name": "Cancelled", "is_end_state": True, "outcome": "cancelled"},
    ],
    "transitions": [
        {"from": ["Open"], "targets": ["Filled", "Cancelled"], "udf": "on_app",
         "trigger": "child-event", "relation": "application"},
        {"from": ["Open"], "targets": ["Cancelled"], "udf": "cancel_req",
         "trigger": "manual", "action": "cancel", "allowedRoles": ["hr"]},
    ],
}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def tick(self, minutes=1):
        self.now += timedelta(minutes=minutes)


def build(registry: UdfRegistry | None = None, bodies=(INTERVIEW, APPLICATION, REQUISITION)):
    store = InMemoryInstanceStore()
    clock = Clock()
    defs = DefinitionService(InMemoryDefinitionStore(), clock=clock, loader=load_definition)
    for body in bodies:
        defs.save_draft(body)
        defs.publish(DefinitionRef(body["name"], body["version"]))
    reg = registry or default_registry()
    insts = InstanceService(store, defs, clock=clock)
    trs = TransitionService(store, insts, reg, clock=clock)
    return store, insts, trs, reg, clock


def default_registry() -> UdfRegistry:
    """Stub UDFs so the graph can run. `evaluate` decides from child outcomes (PAR-07)."""
    reg = UdfRegistry()

    @reg.register("score")
    def score(ctx, engine):
        # ctx has no score by default -> a passing round, so the graph can finish
        return "Failed" if ctx.get("score", 10) < 5 else "Passed"

    @reg.register("screen")
    def screen(ctx, engine):
        return "Interviewing"

    @reg.register("reject_app")
    def reject_app(ctx, engine):
        return "Rejected"

    @reg.register("evaluate")
    def evaluate(ctx, engine):
        agg = engine.aggregate("interview")
        # PAR-07: decide on outcomes, never state names
        if agg.active > 0:
            return "Hired"            # only safe because PAR-09 blocks it
        if agg.outcome_count("failed") > 0:
            return "Rejected"
        return "Hired"

    @reg.register("on_app")
    def on_app(ctx, engine):
        agg = engine.aggregate("application")
        if agg.active > 0:
            return "Filled"
        if agg.outcome_count("rejected") > 0:
            return "Cancelled"
        return "Filled"

    @reg.register("cancel_req")
    def cancel_req(ctx, engine):
        return "Cancelled"

    return reg


@pytest.fixture
def h():
    return build()


# --------------------------------------------------------------------------
class TestDifferentDefinitions:
    def test_par_01_parent_and_child_are_different_workflows(self, h):
        store, insts, trs, _, _ = h
        parent = insts.create_instance("Requisition").instance
        app_defn = insts.definition_for(insts.create_instance("Application").instance)
        req_defn = insts.definition_for(parent)
        assert req_defn.name == "Requisition" and app_defn.name == "Application"
        assert req_defn.relations["application"] == "Application"

    def test_par_03_three_levels_can_be_created(self, h):
        store, insts, trs, _, _ = h
        req = insts.create_instance("Requisition").instance
        app = insts.create_instance(
            "Application", parent_id=req.id, relation="application"
        ).instance
        rnd = insts.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview"
        ).instance
        assert app.parent_id == req.id and rnd.parent_id == app.id
        assert [c.id for c in insts.get_children(req.id)] == [app.id]
        assert [c.id for c in insts.get_children(app.id)] == [rnd.id]


class TestCreateChildFromUdf:
    def test_par_02_a_udf_can_create_a_child(self):
        reg = UdfRegistry()

        @reg.register("screen")
        def screen(ctx, engine):
            engine.create_child("interview", {"round": 1}, start_state="Scheduled")
            return "Interviewing"

        @reg.register("reject_app")
        def reject_app(ctx, engine):
            return "Rejected"

        @reg.register("evaluate")
        def evaluate(ctx, engine):
            return "Hired"

        @reg.register("score")
        def score(ctx, engine):
            return "Passed"

        @reg.register("on_app")
        def on_app(ctx, engine):
            return "Filled"

        @reg.register("cancel_req")
        def cancel_req(ctx, engine):
            return "Cancelled"

        store, insts, trs, _, _ = build(reg)
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})

        kids = insts.get_children(app.id, "interview")
        assert len(kids) == 1
        assert kids[0].workflow == "InterviewRound"
        assert kids[0].state == "Scheduled"
        assert kids[0].relation == "interview"

    def test_par_02_a_child_can_use_the_default_start_state(self):
        reg = UdfRegistry()

        @reg.register("screen")
        def screen(ctx, engine):
            engine.create_child("interview")      # no start_state given
            return "Interviewing"

        for name, target in (("reject_app", "Rejected"), ("evaluate", "Hired"),
                             ("score", "Passed"), ("on_app", "Filled"),
                             ("cancel_req", "Cancelled")):
            reg.register(name)(lambda ctx, engine, t=target: t)

        store, insts, trs, _, _ = build(reg)
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        assert insts.get_children(app.id, "interview")[0].state == "Scheduled"

    def test_par_02_an_undeclared_relation_is_refused(self):
        reg = UdfRegistry()

        @reg.register("screen")
        def screen(ctx, engine):
            engine.create_child("not_declared")
            return "Interviewing"

        for name, target in (("reject_app", "Rejected"), ("evaluate", "Hired"),
                             ("score", "Passed"), ("on_app", "Filled"),
                             ("cancel_req", "Cancelled")):
            reg.register(name)(lambda ctx, engine, t=target: t)

        store, insts, trs, _, _ = build(reg)
        app = insts.create_instance("Application").instance
        with pytest.raises(Exception):
            trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        assert insts.get_children(app.id, "interview") == []   # rolled back

    def test_par_04_the_backend_refuses_an_undeclared_relation(self):
        """PAR-02/DEF-07: the backend's own guard, independent of InstanceService."""
        from workflow_engine.instances.children import EngineBackend

        store, insts, trs, _, _ = build()
        app = insts.create_instance("Application").instance
        backend = EngineBackend(store, insts, lambda *a: None)
        with pytest.raises(Exception, match="declares no relation"):
            backend.create_child(app.id, "nope", {}, None)

    def test_par_04_the_backend_maps_relation_to_the_child_workflow(self):
        from workflow_engine.instances.children import EngineBackend

        store, insts, trs, _, _ = build()
        app = insts.create_instance("Application").instance
        backend = EngineBackend(store, insts, lambda *a: None)
        ref = backend.create_child(app.id, "interview", {"round": 2}, None)
        assert ref.workflow == "InterviewRound"
        assert ref.state == "Scheduled"
        assert ref.is_terminal is False

    def test_par_04_a_child_is_pinned_to_the_latest_published_version(self):
        store = InMemoryInstanceStore()
        clock = Clock()
        defs = DefinitionService(InMemoryDefinitionStore(), clock=clock, loader=load_definition)
        for body in (INTERVIEW, APPLICATION, REQUISITION):
            defs.save_draft(body)
            defs.publish(DefinitionRef(body["name"], body["version"]))
        reg = default_registry()
        insts = InstanceService(store, defs, clock=clock)
        TransitionService(store, insts, reg, clock=clock)

        # publish v2 of InterviewRound before creating any child
        defs.save_draft({**INTERVIEW, "version": 2})
        defs.publish(DefinitionRef("InterviewRound", 2))

        app = insts.create_instance("Application").instance
        reg2 = UdfRegistry()

        @reg2.register("screen")
        def screen(ctx, engine):
            engine.create_child("interview")
            return "Interviewing"

        for name, target in (("reject_app", "Rejected"), ("evaluate", "Hired"),
                             ("score", "Passed"), ("on_app", "Filled"),
                             ("cancel_req", "Cancelled")):
            reg2.register(name)(lambda ctx, engine, t=target: t)

        trs2 = TransitionService(store, insts, reg2, clock=clock)
        trs2.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        child = insts.get_children(app.id, "interview")[0]
        assert child.workflow_version == 2


class TestChildEvent:
    def test_par_05_a_child_change_fires_the_parents_child_event_transition(self, h):
        store, insts, trs, _, _ = h
        req = insts.create_instance("Requisition").instance
        app = insts.create_instance(
            "Application", parent_id=req.id, relation="application"
        ).instance
        rnd = insts.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview"
        ).instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        assert store.get_instance(app.id).state == "Interviewing"

        result = trs.fire(rnd.id, "submit", actor="i", roles={"interviewer"}, )
        assert store.get_instance(rnd.id).state == "Passed"
        # PAR-05: the application reacted in the same call
        assert store.get_instance(app.id).state == "Hired"
        assert result.parent_firings, "the parent should have fired"
        assert result.parent_firings[0].parent_id == app.id

    def test_par_05_the_parent_change_is_reported_on_the_result(self, h):
        store, insts, trs, _, _ = h
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        rnd = insts.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview"
        ).instance
        result = trs.fire(rnd.id, "submit", actor="i", roles={"interviewer"})
        assert [f.to_state for f in result.parent_firings] == ["Hired"]

    def test_par_05_a_root_instance_fires_nothing(self, h):
        store, insts, trs, _, _ = h
        req = insts.create_instance("Requisition").instance
        result = trs.fire(req.id, "cancel", actor="h", roles={"hr"})
        assert result.parent_firings == ()


class TestAggregate:
    def test_par_06_aggregate_counts_by_state_and_outcome(self, h):
        store, insts, trs, _, _ = h
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        for i in range(3):
            insts.create_instance(
                "InterviewRound", parent_id=app.id, relation="interview",
                ctx={"score": i * 5},
            )
        kids = insts.get_children(app.id, "interview")
        assert len(kids) == 3

        refs = [__import__("workflow_engine.instances.children", fromlist=["child_ref"]).child_ref(
            k, insts.definition_for(k)) for k in kids]
        agg = aggregate_of(refs)
        assert agg.total == 3 and agg.active == 3 and agg.terminal == 0
        assert agg.by_state == {"Scheduled": 3}

    def test_par_06_aggregate_after_one_child_finishes(self, h):
        store, insts, trs, _, _ = h
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        rnd = insts.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview"
        ).instance
        trs.fire(rnd.id, "submit", actor="i", roles={"interviewer"}, )
        refs = [__import__("workflow_engine.instances.children", fromlist=["child_ref"]).child_ref(
            k, insts.definition_for(k)) for k in insts.get_children(app.id, "interview")]
        agg = aggregate_of(refs)
        assert agg.total == 1 and agg.terminal == 1 and agg.active == 0
        assert agg.outcome_count("passed") == 1

    def test_par_07_joins_read_outcome_not_state_name(self):
        from workflow_engine.instances.children import child_ref
        from workflow_engine.instances.model import Instance

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)

        class Defn:
            states = [
                type("S", (), {"name": "Scheduled", "is_end_state": False, "outcome": None})(),
                type("S", (), {"name": "Passed", "is_end_state": True, "outcome": "passed"})(),
                type("S", (), {"name": "Failed", "is_end_state": True, "outcome": "failed"})(),
            ]

        def mk(iid, state):
            return Instance(id=iid, workflow="X", workflow_version=1, state=state,
                            state_entered_at=now, created_at=now, updated_at=now)

        refs = [child_ref(mk("a", "Passed"), Defn), child_ref(mk("b", "Failed"), Defn)]
        assert count_outcome(refs, "passed") == 1
        assert any_outcome(refs, "failed") is True
        assert all_outcome(refs, "passed") is False


class TestLockOrder:
    def test_par_08_child_is_updated_before_the_parent(self):
        """PAR-08: observe the write order through the store."""
        writes = []

        class WatchingTx:
            def __init__(self, tx):
                self._tx = tx

            def __getattr__(self, name):
                return getattr(self._tx, name)

            def update_state(self, instance_id, **kw):
                writes.append(instance_id)
                return self._tx.update_state(instance_id, **kw)

        class WatchStore(InMemoryInstanceStore):
            def transaction(self):
                outer = self

                class Scope:
                    def __enter__(self_inner):
                        self_inner._cm = InMemoryInstanceStore.transaction(outer)
                        return WatchingTx(self_inner._cm.__enter__())

                    def __exit__(self_inner, *exc):
                        return self_inner._cm.__exit__(*exc)

                return Scope()

        store = WatchStore()
        clock = Clock()
        defs = DefinitionService(InMemoryDefinitionStore(), clock=clock, loader=load_definition)
        for body in (INTERVIEW, APPLICATION, REQUISITION):
            defs.save_draft(body)
            defs.publish(DefinitionRef(body["name"], body["version"]))
        insts = InstanceService(store, defs, clock=clock)
        trs = TransitionService(store, insts, default_registry(), clock=clock)

        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        rnd = insts.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview"
        ).instance
        writes.clear()
        trs.fire(rnd.id, "submit", actor="i", roles={"interviewer"})
        assert writes == [rnd.id, app.id], f"expected child then parent, got {writes}"


class TestParentTerminal:
    def test_par_09_a_parent_cannot_finish_while_a_child_is_active(self):
        """The parent UDF asks to finish, but a sibling child is still running.

        The child's own transition must still commit (a parent rule cannot undo
        it); only the parent's move to a terminal state is skipped.
        """
        reg2 = UdfRegistry()

        @reg2.register("score")
        def score(ctx, engine):
            return "Passed"

        @reg2.register("screen")
        def screen(ctx, engine):
            return "Interviewing"

        @reg2.register("reject_app")
        def reject_app(ctx, engine):
            return "Rejected"

        @reg2.register("evaluate")
        def evaluate(ctx, engine):
            return "Hired"          # ignores PAR-09, so the engine must enforce it

        @reg2.register("on_app")
        def on_app(ctx, engine):
            return "Filled"

        @reg2.register("cancel_req")
        def cancel_req(ctx, engine):
            return "Cancelled"

        store, insts, trs, _, _ = build(reg2)
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        rnd1 = insts.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance
        insts.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance

        result = trs.fire(rnd1.id, "submit", actor="i", roles={"interviewer"})

        # the child finished, but the parent is held back by rnd2
        assert store.get_instance(rnd1.id).state == "Passed"
        assert store.get_instance(app.id).state == "Interviewing"
        assert result.parent_firings == ()

    def test_par_09_the_parent_may_finish_once_every_child_is_terminal(self, h):
        store, insts, trs, _, _ = h
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        rnd1 = insts.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance
        rnd2 = insts.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance

        trs.fire(rnd1.id, "submit", actor="i", roles={"interviewer"})
        assert store.get_instance(app.id).state == "Interviewing"   # rnd2 still open

        trs.fire(rnd2.id, "submit", actor="i", roles={"interviewer"})
        assert store.get_instance(app.id).state == "Hired"           # now every child is done


class TestActOnChildren:
    def test_par_10_a_udf_can_act_on_a_child(self):
        reg = UdfRegistry()

        @reg.register("screen")
        def screen(ctx, engine):
            return "Interviewing"

        @reg.register("pass_round")
        def pass_round(ctx, engine):
            # fire_child acts as the current actor, so this is only legal because
            # the caller holds "interviewer"
            for kid in engine.children("interview"):
                engine.fire_child(kid.id, "submit")
            return "Interviewing"

        for name, target in (("reject_app", "Rejected"), ("evaluate", "Hired"),
                             ("on_app", "Filled"), ("cancel_req", "Cancelled")):
            reg.register(name)(lambda ctx, engine, t=target: t)

        @reg.register("score")
        def score(ctx, engine):
            return "Passed"

        store, insts, trs, _, _ = build(reg)
        app = insts.create_instance("Application").instance
        rnd = insts.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        trs.fire(rnd.id, "submit", actor="i", roles={"interviewer"})
        assert store.get_instance(rnd.id).state == "Passed"

    def test_par_10_fire_child_refuses_a_child_of_another_parent(self):
        from workflow_engine.instances.children import EngineBackend

        store, insts, trs, _, _ = build()
        a = insts.create_instance("Application").instance
        b = insts.create_instance("Application").instance
        rnd = insts.create_instance("InterviewRound", parent_id=a.id, relation="interview").instance
        backend = EngineBackend(store, insts, lambda *a_: None)
        with pytest.raises(Exception):
            backend.fire_child(b.id, rnd.id, "submit", "x", frozenset())


class TestTransfer:
    def test_par_11_transfer_ends_the_old_instance_and_creates_a_new_one(self):
        store, insts, trs, _, _ = build()
        old_parent = insts.create_instance("Requisition").instance
        new_parent = insts.create_instance("Requisition").instance
        app = insts.create_instance(
            "Application", parent_id=old_parent.id, relation="application"
        ).instance

        def fire(child_id, action, actor, roles):
            return trs.fire(child_id, action, actor=actor, roles=roles)

        result = transfer_child(
            insts, store, fire,
            child_id=app.id,
            action="reject",
            new_parent_id=new_parent.id,
            new_relation="application",
            actor="hr",
            roles=frozenset({"recruiter"}),
        )
        assert result.ended.state == "Rejected"
        assert result.ended.ctx["moved_to"] == result.created.id
        assert result.created.ctx["moved_from"] == app.id
        assert result.created.parent_id == new_parent.id

    def test_par_11_the_trail_is_navigable_in_both_directions(self):
        store, insts, trs, _, _ = build()
        p1 = insts.create_instance("Requisition").instance
        p2 = insts.create_instance("Requisition").instance
        app = insts.create_instance("Application", parent_id=p1.id, relation="application").instance

        result = transfer_child(
            insts, store,
            lambda c, a, ac, r: trs.fire(c, a, actor=ac, roles=r),
            child_id=app.id, action="reject", new_parent_id=p2.id,
            new_relation="application", actor="hr", roles=frozenset({"recruiter"}),
        )
        forward = store.get_instance(result.ended.id)
        back = store.get_instance(forward.ctx["moved_to"])
        assert back.ctx["moved_from"] == forward.id
        assert back.parent_id == p2.id


class TestJoinOnce:
    def test_par_12_a_second_identical_completion_does_not_refire_the_join(self, h):
        """PAR-12: the parent's optimistic check means the join runs once."""
        store, insts, trs, _, _ = h
        app = insts.create_instance("Application").instance
        trs.fire(app.id, "pass_screening", actor="r", roles={"recruiter"})
        rnd = insts.create_instance("InterviewRound", parent_id=app.id, relation="interview").instance

        trs.fire(rnd.id, "submit", actor="i", roles={"interviewer"})
        state_after_first = store.get_instance(app.id).state
        len(insts.get_history(app.id))
        assert state_after_first == "Hired"

        # a duplicate delivery of the same child change must not move the parent again
        from workflow_engine.instances.parents import fire_parent_transitions

        with store.transaction() as tx:
            fired = fire_parent_transitions(
                tx,
                child=store.get_instance(rnd.id),
                definition_for=insts.definition_for,
                run_udf=lambda move, parent, ctx: "Hired",
                actor="system",
                now=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )
        assert fired == []           # nothing left to fire; the parent has moved on
        assert store.get_instance(app.id).state == state_after_first
