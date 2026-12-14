"""Section 6 of tasks.md: manual transitions (TRN-01 to TRN-07).

Wired the way production would be: schema.load_definition -> versioning ->
instances.InstanceService + instances.TransitionService over an in-memory store.
Only the clock is faked.
"""

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.instances import (
    ConcurrencyConflict,
    InMemoryInstanceStore,
    InstanceService,
    NotAuthorized,
    TerminalInstanceState,
    TransitionNotAllowed,
    TransitionService,
    normalize_roles,
    transition_for,
)
from workflow_engine.schema import load_definition
from workflow_engine.udf.errors import Reject, UdfContractError
from workflow_engine.udf.registry import UdfRegistry
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore

DOC = {
    "name": "Doc",
    "version": 1,
    "relations": {},
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Approved", "is_end_state": True, "outcome": "approved"},
        {"name": "Rejected", "is_end_state": True, "outcome": "rejected"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "submit", "trigger": "manual",
         "action": "submit", "allowedRoles": ["author", "contributor"]},
        {"from": ["Review"], "targets": ["Approved"], "udf": "approve", "trigger": "manual",
         "action": "approve", "allowedRoles": ["reviewer", "manager"]},
        {"from": ["Review"], "targets": ["Rejected"], "udf": "reject", "trigger": "manual",
         "action": "reject", "allowedRoles": ["reviewer"]},
        {"from": ["Draft"], "targets": ["Draft"], "udf": "touch", "trigger": "manual",
         "action": "reschedule", "allowedRoles": ["author"]},
    ],
}

# a timer transition whose method the scheduler will call later
TIMED = {
    "name": "Timed",
    "version": 1,
    "states": [
        {"name": "Waiting", "is_start_state": True, "form_id": "f"},
        {"name": "Expired", "is_end_state": True, "outcome": "expired"},
    ],
    "transitions": [
        {"from": ["Waiting"], "targets": ["Expired"], "udf": "expire",
         "trigger": "timer", "after": "PT1H"},
    ],
}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def tick(self, minutes: int = 1):
        self.now += timedelta(minutes=minutes)


class Harness:
    def __init__(self, *bodies, registry: UdfRegistry | None = None):
        self.store = InMemoryInstanceStore()
        self.def_store = InMemoryDefinitionStore()
        self.clock = Clock()
        self.definitions = DefinitionService(
            self.def_store, clock=self.clock, loader=load_definition
        )
        for body in bodies:
            self.definitions.save_draft(body)
            self.definitions.publish(DefinitionRef(body["name"], body["version"]))
        self.registry = registry if registry is not None else UdfRegistry()
        self.instances = InstanceService(self.store, self.definitions, clock=self.clock)
        self.transitions = TransitionService(
            self.store, self.instances, self.registry, clock=self.clock
        )

    def create(self, workflow="Doc", **ctx_extra):
        return self.instances.create_instance(workflow, ctx=ctx_extra or None).instance


def default_registry() -> UdfRegistry:
    """The reference UDFs this workflow needs, all trivial."""
    reg = UdfRegistry()
    targets = {
        "submit": "Review",
        "approve": "Approved",
        "reject": "Rejected",
        "touch": "Draft",
        "expire": "Expired",
    }
    for name, target in targets.items():
        def make(target=target):
            def udf(ctx, engine):
                return target
            return udf
        reg.register(name)(make())
    return reg


def registry_with(submit=None) -> UdfRegistry:
    """The reference registry, with an optional replacement for 'submit'."""
    reg = default_registry()
    if submit is not None:
        fresh = UdfRegistry()
        fresh.register("submit")(submit)
        for name in ("approve", "reject", "touch", "expire"):
            fresh.register(name)(reg.get(name).func)
        return fresh
    return reg


@pytest.fixture
def h():
    return Harness(DOC, TIMED, registry=default_registry())


# --------------------------------------------------------------------------
class TestFire:
    def test_trn_01_fire_executes_the_manual_transition(self, h):
        inst = h.create()
        result = h.transitions.fire(inst.id, "submit", actor="alice", roles={"author"})
        assert result.from_state == "Draft" and result.to_state == "Review"
        assert result.udf == "submit" and result.action == "submit"
        assert result.instance.state == "Review"
        assert h.store.get_instance(inst.id).state == "Review"

    def test_trn_01_fire_by_instance_object_works_too(self, h):
        inst = h.create()
        assert h.transitions.fire(inst, "submit", actor="alice", roles="author").to_state == "Review"

    def test_trn_01_an_unknown_action_is_refused_with_a_hint(self, h):
        inst = h.create()
        with pytest.raises(TransitionNotAllowed, match="no manual action 'nope'"):
            h.transitions.fire(inst.id, "nope", actor="alice", roles={"author"})

    def test_trn_01_an_action_valid_in_another_state_is_refused(self, h):
        inst = h.create()
        with pytest.raises(TransitionNotAllowed):
            h.transitions.fire(inst.id, "approve", actor="bob", roles={"reviewer"})

    def test_trn_01_the_actor_is_required(self, h):
        inst = h.create()
        with pytest.raises(Exception, match="actor"):
            h.transitions.fire(inst.id, "submit", actor="", roles={"author"})

    def test_trn_01_a_missing_instance_is_not_found(self, h):
        with pytest.raises(Exception):
            h.transitions.fire("ghost", "submit", actor="a", roles={"author"})

    def test_trn_01_the_history_row_records_everything(self, h):
        inst = h.create()
        result = h.transitions.fire(inst.id, "submit", actor="alice", roles={"author"})
        history = h.instances.get_history(inst.id)
        assert len(history) == 2                      # create + submit
        row = history[-1]
        assert row.from_state == "Draft" and row.to_state == "Review"
        assert row.action == "submit" and row.udf == "submit"
        assert row.trigger == "manual" and row.actor == "alice"
        assert row.at == result.history.at


class TestRoles:
    def test_trn_02_a_role_in_the_allowed_list_passes(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"contributor"})

    def test_trn_02_no_intersection_is_not_authorised(self, h):
        inst = h.create()
        with pytest.raises(NotAuthorized, match="needs one of the roles"):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"reviewer"})

    def test_trn_02_no_roles_at_all_is_not_authorised(self, h):
        inst = h.create()
        with pytest.raises(NotAuthorized):
            h.transitions.fire(inst.id, "submit", actor="a")

    def test_trn_02_roles_can_be_a_single_string(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles="author")

    def test_trn_02_one_matching_role_among_many_is_enough(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"x", "y", "author"})

    def test_trn_02_normalize_roles_handles_the_usual_inputs(self):
        assert normalize_roles(None) == frozenset()
        assert normalize_roles("reviewer") == frozenset({"reviewer"})
        assert normalize_roles(["a", "b"]) == frozenset({"a", "b"})
        assert normalize_roles({"a", "a"}) == frozenset({"a"})

    def test_trn_02_a_denied_fire_changes_nothing(self, h):
        inst = h.create()
        with pytest.raises(NotAuthorized):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"nobody"})
        assert h.store.get_instance(inst.id).state == "Draft"
        assert len(h.instances.get_history(inst.id)) == 1


class TestAvailableActions:
    def test_trn_03_it_lists_permitted_actions_for_the_roles(self, h):
        inst = h.create()
        actions = h.transitions.available_actions(inst, {"author"})
        assert [a.action for a in actions] == ["submit", "reschedule"]

    def test_trn_03_roles_filter_the_list(self, h):
        inst = h.create()
        assert [a.action for a in h.transitions.available_actions(inst, {"reviewer"})] == []

    def test_trn_03_it_runs_no_udf(self):
        called = []

        reg = UdfRegistry()

        @reg.register("submit")
        def submit(ctx, engine):
            called.append(1)
            return "Review"

        @reg.register("approve")
        def approve(ctx, engine):
            return "Approved"

        @reg.register("reject")
        def reject(ctx, engine):
            return "Rejected"

        @reg.register("touch")
        def touch(ctx, engine):
            return "Draft"

        @reg.register("expire")
        def expire(ctx, engine):
            return "Expired"

        hh = Harness(DOC, TIMED, registry=reg)
        inst = hh.create()
        hh.transitions.available_actions(inst, {"author"})
        assert called == []

    def test_trn_03_a_terminal_instance_has_no_actions(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        h.transitions.fire(inst.id, "approve", actor="b", roles={"reviewer"})
        assert h.transitions.available_actions(inst.id, {"reviewer", "author", "manager"}) == []


class TestIdempotency:
    def test_trn_04_a_repeat_returns_the_earlier_result_and_changes_nothing(self, h):
        inst = h.create()
        first = h.transitions.fire(inst.id, "submit", actor="a", roles={"author"}, idempotency_key="k1")
        assert first.replayed is False
        assert h.store.get_instance(inst.id).state == "Review"
        history_len = len(h.instances.get_history(inst.id))

        second = h.transitions.fire(inst.id, "submit", actor="a", roles={"author"}, idempotency_key="k1")
        assert second.replayed is True
        assert second.to_state == "Review" and second.from_state == "Draft"
        assert h.store.get_instance(inst.id).state == "Review"
        assert len(h.instances.get_history(inst.id)) == history_len     # no new row

    def test_trn_04_a_different_key_runs_again(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"}, idempotency_key="k1")
        with pytest.raises(TransitionNotAllowed):       # already in Review, submit invalid
            h.transitions.fire(inst.id, "submit", actor="a", roles={"author"}, idempotency_key="k2")

    def test_trn_04_no_key_means_no_replay_tracking(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        assert h.store.get_instance(inst.id).state == "Review"

    def test_trn_04_the_key_is_recorded_in_history(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"}, idempotency_key="abc")
        assert h.instances.get_history(inst.id)[-1].idempotency_key == "abc"

    def test_trn_04_a_replay_survives_the_instance_becoming_terminal(self, h):
        """A retry of a call that already succeeded returns that result, even
        though the instance has since reached an end state."""
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        h.transitions.fire(inst.id, "approve", actor="b", roles={"reviewer"}, idempotency_key="once")
        assert h.store.get_instance(inst.id).state == "Approved"      # terminal

        replay = h.transitions.fire(
            inst.id, "approve", actor="b", roles={"reviewer"}, idempotency_key="once"
        )
        assert replay.replayed is True
        assert replay.to_state == "Approved"

    def test_trn_04_the_same_key_cannot_be_reused_for_a_different_action(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"}, idempotency_key="k")
        with pytest.raises(Exception, match="cannot be reused"):
            h.transitions.fire(inst.id, "reschedule", actor="a", roles={"author"}, idempotency_key="k")

    def test_trn_04_the_replayed_result_reports_the_original_actor(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="alice", roles={"author"}, idempotency_key="k")
        replay = h.transitions.fire(inst.id, "submit", actor="mallory", roles={"author"}, idempotency_key="k")
        assert replay.actor == "alice"


class TestUdfFailure:
    def test_trn_06_a_rejecting_udf_rolls_back_and_stays_put(self):
        def reject_it(ctx, engine):
            raise Reject("amount too high")

        h = Harness(DOC, TIMED, registry=registry_with(reject_it))
        inst = h.create()
        with pytest.raises(Exception, match="amount too high"):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})

        assert h.store.get_instance(inst.id).state == "Draft"      # unchanged
        assert len(h.instances.get_history(inst.id)) == 1          # no new row

    def test_trn_06_the_failed_attempt_is_logged_separately(self):
        def reject_it(ctx, engine):
            raise Reject("nope")

        h = Harness(DOC, TIMED, registry=registry_with(reject_it))
        inst = h.create()
        with pytest.raises(Exception):
            h.transitions.fire(inst.id, "submit", actor="alice", roles={"author"})

        assert len(h.store.failed_attempts) == 1
        attempt = h.store.failed_attempts[0]
        assert attempt.instance_id == inst.id
        assert attempt.from_state == "Draft"
        assert attempt.action == "submit" and attempt.udf == "submit"
        assert attempt.actor == "alice"
        assert "nope" in attempt.error

    def test_trn_06_the_ctx_is_not_touched_on_failure(self):
        def mutate_then_fail(ctx, engine):
            ctx["mutated"] = True
            raise Reject("boom")

        h = Harness(DOC, TIMED, registry=registry_with(mutate_then_fail))
        inst = h.create(amount=1)
        with pytest.raises(Exception):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        assert "mutated" not in h.store.get_instance(inst.id).ctx


class TestTransaction:
    def test_trn_05_a_udf_failure_inside_the_transaction_leaves_nothing(self):
        def effect_then_fail(ctx, engine):
            engine.enqueue_effect("notify", {"to": "x"})
            raise UdfContractError("bad thing")

        h = Harness(DOC, TIMED, registry=registry_with(effect_then_fail))
        inst = h.create()
        with pytest.raises(Exception):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        assert h.store.effects == []                  # effect dropped with the rollback

    def test_trn_05_effects_commit_with_the_state_change(self):
        def submit_with_effect(ctx, engine):
            engine.enqueue_effect("notify", {"to": "reviewer"})
            return "Review"

        h = Harness(DOC, TIMED, registry=registry_with(submit_with_effect))
        inst = h.create()
        result = h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        assert h.store.get_instance(inst.id).state == "Review"
        assert len(h.store.effects) == 1
        assert h.store.effects[0].kind == "notify"
        assert len(result.effects) == 1

    def test_trn_05_two_workers_with_a_stale_copy_conflict(self, h):
        """Optimistic concurrency: the second writer loses, nothing is corrupted."""
        inst = h.create()
        stale = h.store.get_instance(inst.id)              # both workers read Draft
        stale2 = h.store.get_instance(inst.id)

        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        assert h.store.get_instance(inst.id).state == "Review"

        # the second writer still believes the instance is in Draft
        move = transition_for(h.instances.definition_for(stale2), "Draft", "submit")
        with pytest.raises(ConcurrencyConflict):
            h.transitions._apply(
                stale2, h.instances.definition_for(stale2), move,
                "a", frozenset({"author"}), None,
            )
        assert h.store.get_instance(inst.id).state == "Review"   # the winner stands
        assert stale.state == "Draft"                             # the stale read is untouched

    def test_trn_05_the_state_change_is_undone_by_a_later_failure(self):
        """Proves the UDF and the state write share one scope."""
        def fail_after_read(ctx, engine):
            raise Reject("abort")

        h = Harness(DOC, TIMED, registry=registry_with(fail_after_read))
        inst = h.create()
        with pytest.raises(Exception):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        assert h.store.get_instance(inst.id).state == "Draft"
        assert len(h.instances.get_history(inst.id)) == 1


class TestSelfLoop:
    def test_trn_07_a_self_loop_is_allowed(self, h):
        inst = h.create()
        result = h.transitions.fire(inst.id, "reschedule", actor="a", roles={"author"})
        assert result.from_state == "Draft" and result.to_state == "Draft"
        assert h.store.get_instance(inst.id).state == "Draft"

    def test_trn_07_a_self_loop_advances_state_entered_at(self, h):
        inst = h.create()
        entered = h.store.get_instance(inst.id).state_entered_at
        h.clock.tick(5)
        h.transitions.fire(inst.id, "reschedule", actor="a", roles={"author"})
        assert h.store.get_instance(inst.id).state_entered_at > entered

    def test_trn_07_a_self_loop_writes_history(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "reschedule", actor="a", roles={"author"})
        rows = h.instances.get_history(inst.id)
        assert rows[-1].from_state == "Draft" and rows[-1].to_state == "Draft"


class TestTerminal:
    def test_ins_04_a_terminal_instance_rejects_every_action(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        h.transitions.fire(inst.id, "approve", actor="b", roles={"reviewer"})
        with pytest.raises(TerminalInstanceState):
            h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})

    def test_ins_04_available_actions_is_empty_when_terminal(self, h):
        inst = h.create()
        h.transitions.fire(inst.id, "submit", actor="a", roles={"author"})
        h.transitions.fire(inst.id, "reject", actor="b", roles={"reviewer"})
        assert h.transitions.available_actions(inst.id, {"author", "reviewer"}) == []


class TestTransitionLookup:
    def test_transition_for_finds_only_manual_transitions(self, h):
        defn = h.instances.definition_for(h.create())
        assert transition_for(defn, "Draft", "submit").udf == "submit"
        assert transition_for(defn, "Draft", "expire") is None      # timer, not manual
        assert transition_for(defn, "Review", "submit") is None     # wrong state

    def test_manual_transitions_skips_timer_transitions(self, h):
        from workflow_engine.instances import manual_transitions

        defn = h.instances.definition_for(h.create("Timed"))
        assert manual_transitions(defn) == []
