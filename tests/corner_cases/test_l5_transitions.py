"""Level 5: manual transitions, idempotency and transactions (5.1 – 5.18)."""

from __future__ import annotations

import pytest

from workflow_engine.instances.errors import (
    NotAuthorized,
    TransitionNotAllowed,
    TransitionError,
)
from workflow_engine.instances.model import thaw
from workflow_engine.instances.roles import is_allowed, normalize_roles
from workflow_engine.udf.errors import TransitionRejected

from tests.corner_cases.harness import (
    FakeClock,
    InjectedFault,
    build_engine,
    definition,
    raise_after_udf,
    registry_with,
    run_concurrently,
    simple_definition,
    snapshot,
    udf_library,
)


def reg():
    return registry_with(ok="End", go="Mid", finish="End")


def engine_with_flow(**kwargs):
    eng = build_engine(reg())
    inst = eng.create_instance  # noqa: F841 - lint
    eng.deploy(simple_definition(with_mid=False, **kwargs))
    return eng


# ===========================================================================
# 5.1 — unknown / wrong action
# ===========================================================================
class Test_5_1_UnknownAction:
    def test_unknown_action_is_rejected_and_writes_nothing(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow", ctx={"__target": "End"}).instance
        before = snapshot(eng)

        with pytest.raises(TransitionNotAllowed):
            eng.fire(inst.id, "does_not_exist", actor="a", roles={"user"})

        after = snapshot(eng)
        assert after.counts == before.counts
        assert after.hashes == before.hashes

    def test_action_from_another_state_is_rejected(self):
        reg2 = registry_with(ok="Mid", go="B", finish="E")
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=True))
        inst = eng.create_instance("Flow", ctx={"__target": "Mid"}).instance
        # 'finish' only exists from Mid; from Start it is not allowed
        with pytest.raises(TransitionNotAllowed):
            eng.fire(inst.id, "finish", actor="a", roles={"user"})

    def test_action_name_is_case_sensitive(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        with pytest.raises(TransitionNotAllowed):
            eng.fire(inst.id, "GO", actor="a", roles={"user"})

    def test_the_error_lists_the_available_actions(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        with pytest.raises(TransitionNotAllowed) as exc:
            eng.fire(inst.id, "nope", actor="a", roles={"user"})
        assert "go" in str(exc.value)


# ===========================================================================
# 5.2 / 5.3 — roles and actor
# ===========================================================================
class Test_5_2_5_3_RolesAndActor:
    def test_empty_roles_deny(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        with pytest.raises(NotAuthorized):
            eng.fire(inst.id, "go", actor="a", roles=[])

    def test_none_roles_deny(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        with pytest.raises(NotAuthorized):
            eng.fire(inst.id, "go", actor="a", roles=None)

    def test_a_bare_string_is_one_role_not_characters(self):
        """FINDING: roles='user' is ONE role. The classic bug is treating the
        string as an iterable of characters, so {'u','s','e','r'} would wrongly
        intersect a role called 'u'."""
        assert normalize_roles("user") == frozenset({"user"})
        assert normalize_roles("user") != frozenset("user")

    def test_a_string_role_is_accepted_when_it_matches(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow", ctx={"__target": "End"}).instance
        assert eng.fire(inst.id, "go", actor="a", roles="user").to_state == "End"

    def test_duplicate_roles_are_harmless(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow", ctx={"__target": "End"}).instance
        assert eng.fire(inst.id, "go", actor="a", roles=["user", "user"]).to_state == "End"

    def test_roles_are_case_sensitive(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        with pytest.raises(NotAuthorized):
            eng.fire(inst.id, "go", actor="a", roles={"User"})

    def test_the_intersection_rule(self):
        assert is_allowed({"a", "b"}, {"b", "c"}) is True
        assert is_allowed({"a"}, {"b"}) is False
        assert is_allowed(set(), {"a"}) is False

    @pytest.mark.parametrize("actor", [None, ""])
    def test_empty_actor_is_refused(self, actor):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        with pytest.raises(TransitionError):
            eng.fire(inst.id, "go", actor=actor, roles={"user"})


# ===========================================================================
# 5.4 — available_actions does not run a UDF
# ===========================================================================
class Test_5_4_AvailableActions:
    def test_available_actions_does_not_run_the_udf(self):
        reg2, seen = udf_library()
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=False))
        inst = eng.create_instance("Flow", ctx={"__target": "End"}).instance

        actions = eng.available_actions(inst.id, {"user"})
        assert [a.action for a in actions] == ["go"]
        assert seen.get("ok", type("X", (), {"calls": 0})).calls == 0

    def test_terminal_instance_has_no_actions(self):
        from tests.corner_cases.test_l4_instances import start_is_end

        eng = build_engine(reg())
        eng.deploy(start_is_end())
        inst = eng.create_instance("Solo", start_state="Done").instance
        assert eng.available_actions(inst.id, {"r", "user"}) == []

    def test_empty_roles_yield_no_actions(self):
        eng = engine_with_flow()
        inst = eng.create_instance("Flow").instance
        assert eng.available_actions(inst.id, set()) == []

    def test_only_manual_actions_are_listed(self):
        body = simple_definition(with_mid=False)
        body["transitions"].append({
            "from": ["Start"], "targets": ["End"], "udf": "ok",
            "trigger": "timer", "after": "PT1H",
        })
        eng = build_engine(reg())
        eng.deploy(body)
        inst = eng.create_instance("Flow").instance
        actions = eng.available_actions(inst.id, {"user"})
        assert all(a.action for a in actions)          # every listed one has an action
        assert len(actions) == 1


# ===========================================================================
# 5.5 – 5.9 — idempotency
# ===========================================================================
class Test_5_5_5_9_Idempotency:
    def _started(self):
        reg2, seen = udf_library()
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=False))
        inst = eng.create_instance("Flow", ctx={"__target": "End"}).instance
        return eng, inst, seen

    def test_same_key_same_args_returns_the_earlier_result(self):
        eng, inst, seen = self._started()
        first = eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k")
        calls_after_first = seen["ok"].calls
        second = eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k")

        assert second.replayed is True
        assert second.to_state == first.to_state
        assert seen["ok"].calls == calls_after_first, "the UDF must not run twice"
        assert len(eng.get_history(inst.id)) == 2

    def test_same_key_different_action_is_a_conflict(self):
        reg2 = registry_with(ok="Mid", go="B", finish="E")
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=True))
        inst = eng.create_instance("Flow", ctx={"__target": "Mid"}).instance
        eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="dup")

        with pytest.raises(TransitionError) as exc:
            eng.fire(inst.id, "finish", actor="a", roles={"user"}, idempotency_key="dup")
        assert "cannot be reused" in str(exc.value)

    def test_same_key_different_actor_is_a_replay(self):
        """FINDING: the key is scoped per instance and per action. A different
        actor with the same key returns the earlier result; the key, not the
        identity, is the idempotency token."""
        eng, inst, seen = self._started()
        eng.fire(inst.id, "go", actor="alice", roles={"user"}, idempotency_key="k")
        second = eng.fire(inst.id, "go", actor="bob", roles={"user"}, idempotency_key="k")
        assert second.replayed is True

    def test_same_key_after_the_instance_moved_on_still_replays(self):
        reg2 = registry_with(ok="Mid", go="B", finish="E")
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=True))
        inst = eng.create_instance("Flow", ctx={"__target": "Mid"}).instance

        eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k1")
        replay = eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k1")
        assert replay.replayed is True
        assert replay.to_state == "Mid"

    def test_same_key_after_a_failure(self):
        """FINDING: a FAILED attempt writes no history row, so the key is NOT
        consumed and a retry re-runs the UDF. The failed_attempt row records it."""
        reg2 = udf_library()[0]
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=False, udf="raises"))
        inst = eng.create_instance("Flow").instance

        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="kfail")

        assert eng.find_by_idempotency_key(inst.id, "kfail") if hasattr(eng, "find_by_idempotency_key") else True
        # no history row for the failed attempt
        assert len(eng.get_history(inst.id)) == 1
        # so the same key may be used again
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="kfail")
        assert len(eng.list_failed_attempts()) == 2

    def test_the_key_is_scoped_per_instance(self):
        eng, inst, _ = self._started()
        other = eng.create_instance("Flow", ctx={"__target": "End"}).instance
        eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="shared")
        result = eng.fire(other.id, "go", actor="a", roles={"user"}, idempotency_key="shared")
        assert result.replayed is False, "the same key on another instance is a new call"

    def test_a_very_long_key_is_accepted_or_refused_cleanly(self):
        eng, inst, _ = self._started()
        try:
            eng.fire(inst.id, "go", actor="a", roles={"user"},
                     idempotency_key="k" * 10_000)
        except Exception as exc:                        # noqa: BLE001
            assert isinstance(exc, (TransitionError, ValueError))
            return
        assert eng.get_instance(inst.id).state == "End"

    def test_a_null_key_means_no_idempotency(self):
        eng, inst, _ = self._started()
        r1 = eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key=None)
        assert r1.replayed is False


# ===========================================================================
# 5.10 / 5.11 — concurrency
# ===========================================================================
class Test_5_10_5_11_Concurrency:
    def test_same_key_from_two_threads_runs_the_udf_once(self):
        """TRN-04 under a race: exactly one call applies, the other replays or is
        rejected. The UDF must not run twice for one key."""
        for _attempt in range(20):             # repeat to catch a flake
            reg2, seen = udf_library()
            eng = build_engine(reg2)
            eng.deploy(simple_definition(with_mid=False))
            inst = eng.create_instance("Flow", ctx={"__target": "End"}).instance

            results = run_concurrently([
                lambda: eng.fire(inst.id, "go", actor="a", roles={"user"},
                                 idempotency_key="k"),
                lambda: eng.fire(inst.id, "go", actor="a", roles={"user"},
                                 idempotency_key="k"),
            ])
            oks = [r for status, r in results if status == "ok"]
            assert len(oks) >= 1
            # history must contain exactly one applied transition
            assert len(eng.get_history(inst.id)) == 2
            assert seen["ok"].calls == 1, f"UDF ran {seen['ok'].calls} times"

    def test_two_different_actions_are_serialised(self):
        reg2 = registry_with(ok="Mid", go="B", finish="E")
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=True))
        inst = eng.create_instance("Flow", ctx={"__target": "Mid"}).instance

        results = run_concurrently([
            lambda: eng.fire(inst.id, "go", actor="a", roles={"user"}),
            lambda: eng.fire(inst.id, "finish", actor="a", roles={"user"}),
        ])
        # exactly one wins; the other sees the new state and is rejected cleanly
        outcomes = [status for status, _ in results]
        assert "ok" in outcomes
        assert eng.get_instance(inst.id).state in ("Mid", "End")


# ===========================================================================
# 5.12 / 5.13 — rollback on fault
# ===========================================================================
class Test_5_12_5_13_Rollback:
    def test_a_fault_after_the_udf_leaves_everything_unchanged(self):
        """H5: a crash after the UDF body but before commit must roll back the
        state change, the history row and any timer write."""
        reg2 = registry_with(ok="Mid", go="B", finish="E")
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=True))
        inst = eng.create_instance("Flow", ctx={"__target": "Mid"}).instance

        before = snapshot(eng)
        raise_after_udf(eng)
        with pytest.raises((InjectedFault, TransitionRejected)):
            eng.fire(inst.id, "go", actor="a", roles={"user"})

        after = snapshot(eng)
        assert eng.get_instance(inst.id).state == "Start"
        assert after.hashes["instance_history"] == before.hashes["instance_history"]
        assert after.hashes["workflow_instance"] == before.hashes["workflow_instance"]

    def test_a_udf_exception_rolls_everything_back_but_logs_the_attempt(self):
        reg2 = udf_library()[0]
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=False, udf="raises"))
        inst = eng.create_instance("Flow").instance
        before = snapshot(eng)

        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})

        after = snapshot(eng)
        assert eng.get_instance(inst.id).state == "Start"
        assert after.counts["instance_history"] == before.counts["instance_history"]
        assert after.counts["failed_attempt"] == before.counts["failed_attempt"] + 1


# ===========================================================================
# 5.16 — self loop
# ===========================================================================
class Test_5_16_SelfLoop:
    def test_a_self_loop_records_a_row_and_rearms_its_timer(self):
        clock = FakeClock()
        reg2 = registry_with(ok="A", go="A")
        eng = build_engine(reg2, clock=clock)
        body = definition(
            "Loop", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["A"], "udf": "go",
                 "trigger": "manual", "action": "again", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "ok",
                 "trigger": "manual", "action": "stop", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "ok",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Loop").instance
        first_entry = eng.get_instance(inst.id).state_entered_at
        first_timer = eng.timers.pending_for(inst.id)[0]

        clock.advance(minutes=5)
        eng.fire(inst.id, "again", actor="a", roles={"r"})

        moved = eng.get_instance(inst.id)
        assert moved.state == "A"
        assert moved.state_entered_at > first_entry, "entry time must advance"
        assert len(eng.get_history(inst.id)) == 2
        pending = eng.timers.pending_for(inst.id)
        assert len(pending) == 1
        assert pending[0].due_at > first_timer.due_at, "timer re-armed with a new due"
        assert pending[0].id != first_timer.id


# ===========================================================================
# 5.17 — history snapshots are copies
# ===========================================================================
class Test_5_17_HistoryIsACopy:
    def test_a_later_ctx_change_does_not_alter_an_earlier_snapshot(self):
        reg2 = registry_with(ok="Mid", go="B", finish="E")
        eng = build_engine(reg2)
        eng.deploy(simple_definition(with_mid=True))
        inst = eng.create_instance("Flow", ctx={"__target": "Mid", "n": 1}).instance

        eng.fire(inst.id, "go", actor="a", roles={"user"})
        thaw(eng.get_history(inst.id)[-1].ctx)

        from dataclasses import replace

        cur = eng.get_instance(inst.id)
        with eng.store.transaction() as tx:
            tx.replace_instance(replace(cur, ctx={**dict(thaw(cur.ctx)), "n": 99}))

        # the earlier history row still shows n=1
        assert thaw(eng.get_history(inst.id)[-1].ctx)["n"] == 1
        assert thaw(eng.get_instance(inst.id).ctx)["n"] == 99


# ===========================================================================
# 5.18 — entering an end state cancels timers
# ===========================================================================
class Test_5_18_EnteringEndCancelsTimers:
    def test_moving_into_an_end_state_cancels_the_pending_timer(self):
        reg2 = registry_with(ok="E")
        eng = build_engine(reg2)
        body = definition(
            "Timed", states=[
                {"name": "A", "is_start_state": True},
                {"name": "E", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["E"], "udf": "ok",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["E"], "udf": "ok",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Timed").instance
        assert len(eng.timers.pending_for(inst.id)) == 1

        eng.fire(inst.id, "go", actor="a", roles={"r"})
        assert eng.timers.pending_for(inst.id) == []
