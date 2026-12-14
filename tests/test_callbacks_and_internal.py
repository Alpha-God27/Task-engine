"""Callbacks and internal transitions.

Callbacks are the transitions-style hooks: `before`, `after`, `on_enter`, `on_exit`.
They differ from a UDF in one decisive way — they cannot choose the target state.
That separation is the point of a separate registry.
"""

from __future__ import annotations

import pytest

from workflow_engine import Config, Engine
from workflow_engine.udf import UdfRegistry
from workflow_engine.udf.callbacks import CallbackError, CallbackRegistry


def _engine(callbacks, *, registry=None, clock=None):
    reg = registry or UdfRegistry()
    if registry is None:
        reg.register("go")(lambda ctx, e: "Done")
        reg.register("note")(lambda ctx, e: "Working")
    return Engine(Config(registry=reg, callbacks=callbacks, clock=clock))


def _body(**transition_extra):
    move = {
        "from": ["Working"], "targets": ["Done"], "udf": "go",
        "trigger": "manual", "action": "finish", "allowedRoles": ["r"],
    }
    move.update(transition_extra)
    return {
        "name": "Cb", "version": 1,
        "states": [
            {"name": "Working", "is_start_state": True},
            {"name": "Done", "is_end_state": True, "outcome": "ok"},
        ],
        "transitions": [move],
    }


class TestCallbackOrder:
    def test_they_run_before_exit_udf_after_enter(self):
        seen: list[str] = []
        cbs = CallbackRegistry()

        @cbs.register("b")
        def b(ctx, engine):
            seen.append("before")

        @cbs.register("x")
        def x(ctx, engine):
            seen.append("on_exit")

        @cbs.register("a")
        def a(ctx, engine):
            seen.append("after")

        @cbs.register("e")
        def e(ctx, engine):
            seen.append("on_enter")

        body = _body(before=["b"], afterCallbacks=["a"])
        body["states"][0]["on_exit"] = ["x"]
        body["states"][1]["on_enter"] = ["e"]

        eng = _engine(cbs)
        eng.deploy(body)
        inst = eng.create_instance("Cb").instance
        eng.fire(inst.id, "finish", actor="a", roles={"r"})
        eng.close()

        assert seen == ["before", "on_exit", "after", "on_enter"]

    def test_on_enter_does_not_fire_at_creation(self):
        """transitions documents the same: entering via `initial` is not an entry."""
        seen: list[str] = []
        cbs = CallbackRegistry()
        cbs.add("e", lambda ctx, engine: seen.append("enter"))

        body = _body()
        body["states"][0]["on_enter"] = ["e"]

        eng = _engine(cbs)
        eng.deploy(body)
        eng.create_instance("Cb")
        eng.close()
        assert seen == []


class TestCallbackTransactions:
    def test_a_failing_before_callback_rolls_the_move_back(self):
        cbs = CallbackRegistry()

        @cbs.register("boom")
        def boom(ctx, engine):
            raise RuntimeError("callback exploded")

        eng = _engine(cbs)
        eng.deploy(_body(before=["boom"]))
        inst = eng.create_instance("Cb").instance

        with pytest.raises(Exception):
            eng.fire(inst.id, "finish", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).state == "Working"
        eng.close()

    def test_a_failing_on_enter_callback_rolls_the_move_back(self):
        cbs = CallbackRegistry()

        @cbs.register("boom")
        def boom(ctx, engine):
            raise RuntimeError("nope")

        body = _body()
        body["states"][1]["on_enter"] = ["boom"]

        eng = _engine(cbs)
        eng.deploy(body)
        inst = eng.create_instance("Cb").instance

        with pytest.raises(Exception):
            eng.fire(inst.id, "finish", actor="a", roles={"r"})
        # the state change and the history row are both gone
        assert eng.get_instance(inst.id).state == "Working"
        assert len(eng.get_history(inst.id)) == 1
        eng.close()


class TestCallbackCtx:
    def test_before_can_prepare_ctx_for_the_udf(self):
        cbs = CallbackRegistry()
        cbs.add("prep", lambda ctx, engine: ctx.__setitem__("prepared", True))

        reg = UdfRegistry()

        @reg.register("go")
        def go(ctx, engine):
            return "Done" if ctx.get("prepared") else "Fail"

        eng = _engine(cbs, registry=reg)
        eng.deploy(_body(before=["prep"]))
        inst = eng.create_instance("Cb").instance
        eng.fire(inst.id, "finish", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).state == "Done"
        eng.close()

    def test_after_can_record_ctx_and_it_is_stored(self):
        cbs = CallbackRegistry()
        cbs.add("stamp", lambda ctx, engine: ctx.__setitem__("stamped", True))

        eng = _engine(cbs)
        eng.deploy(_body(afterCallbacks=["stamp"]))
        inst = eng.create_instance("Cb").instance
        eng.fire(inst.id, "finish", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).ctx["stamped"] is True
        eng.close()

    def test_the_handle_is_available_inside_a_callback(self):
        """A callback gets the same narrow handle a UDF does."""
        cbs = CallbackRegistry()
        seen: dict = {}

        @cbs.register("who")
        def who(ctx, engine):
            seen["actor"] = engine.actor
            seen["roles"] = set(engine.roles)

        eng = _engine(cbs)
        eng.deploy(_body(before=["who"]))
        inst = eng.create_instance("Cb").instance
        eng.fire(inst.id, "finish", actor="alice", roles={"r"})
        eng.close()
        assert seen == {"actor": "alice", "roles": {"r"}}


class TestCallbackRegistry:
    def test_an_unregistered_name_is_a_clear_error(self):
        eng = _engine(CallbackRegistry())
        eng.deploy(_body(before=["nope"]))
        inst = eng.create_instance("Cb").instance
        with pytest.raises(Exception) as exc:
            eng.fire(inst.id, "finish", actor="a", roles={"r"})
        assert "not registered" in str(exc.value)
        eng.close()

    def test_a_definition_with_no_callbacks_needs_no_registry(self):
        eng = _engine(None)
        eng.deploy(_body())
        inst = eng.create_instance("Cb").instance
        eng.fire(inst.id, "finish", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).state == "Done"
        eng.close()

    def test_get_and_contains(self):
        cbs = CallbackRegistry()
        cbs.add("x", lambda ctx, engine: None)
        assert "x" in cbs
        assert "y" not in cbs
        assert cbs.get("x") is not None
        with pytest.raises(CallbackError):
            cbs.get("y")


class TestCallbacksOnTimerMoves:
    def test_a_timer_that_moves_runs_on_exit_and_on_enter(self):
        """A timer is just another way to move: the hooks must not be skipped.

        This was a real bug. The scheduler called execute_udf directly and ignored
        callbacks, so on_enter/on_exit silently did not run for exactly the
        transitions nobody is watching.
        """
        from datetime import datetime, timezone

        from workflow_engine.testing import FakeClock

        seen: list[str] = []
        cbs = CallbackRegistry()
        cbs.add("x", lambda ctx, engine: seen.append("exit"))
        cbs.add("e", lambda ctx, engine: seen.append("enter"))

        clock = FakeClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
        reg = UdfRegistry()
        reg.register("expire")(lambda ctx, e: "Done")

        body = {
            "name": "T", "version": 1,
            "states": [
                {"name": "Waiting", "is_start_state": True, "on_exit": ["x"]},
                {"name": "Done", "is_end_state": True, "outcome": "ok",
                 "on_enter": ["e"]},
            ],
            "transitions": [
                {"from": ["Waiting"], "targets": ["Done"], "udf": "expire",
                 "trigger": "timer", "after": "PT1H"},
            ],
        }
        eng = Engine(Config(registry=reg, callbacks=cbs, clock=clock))
        eng.deploy(body)
        inst = eng.create_instance("T").instance

        clock.advance(hours=2)
        eng.run_scheduler_once()
        eng.close()

        assert eng.get_instance(inst.id).state == "Done"
        assert seen == ["exit", "enter"]

    def test_a_timer_whose_callback_fails_rolls_the_move_back(self):
        from datetime import datetime, timezone

        from workflow_engine.testing import FakeClock

        cbs = CallbackRegistry()

        @cbs.register("boom")
        def boom(ctx, engine):
            raise RuntimeError("no")

        clock = FakeClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
        reg = UdfRegistry()
        reg.register("expire")(lambda ctx, e: "Done")

        body = {
            "name": "T", "version": 1,
            "states": [
                {"name": "Waiting", "is_start_state": True},
                {"name": "Done", "is_end_state": True, "outcome": "ok",
                 "on_enter": ["boom"]},
            ],
            "transitions": [
                {"from": ["Waiting"], "targets": ["Done"], "udf": "expire",
                 "trigger": "timer", "after": "PT1H"},
            ],
        }
        eng = Engine(Config(registry=reg, callbacks=cbs, clock=clock))
        eng.deploy(body)
        inst = eng.create_instance("T").instance

        clock.advance(hours=2)
        eng.run_scheduler_once()
        # the move rolled back; the timer is retried or failed, not applied
        assert eng.get_instance(inst.id).state == "Waiting"
        eng.close()


class TestInternalTransitions:
    def test_it_records_without_moving(self):
        eng = _engine(CallbackRegistry())
        body = _body()
        body["transitions"].append({
            "from": ["Working"], "targets": ["Working"], "udf": "note",
            "trigger": "manual", "action": "note", "allowedRoles": ["r"],
            "internal": True,
        })
        eng.deploy(body)
        inst = eng.create_instance("Cb", ctx={"n": 0}).instance

        eng.fire(inst.id, "note", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).state == "Working"
        rows = eng.get_history(inst.id)
        assert [r.trigger for r in rows] == ["create", "internal"]
        assert rows[-1].action == "note"
        eng.close()

    def test_it_does_not_run_on_enter_or_on_exit(self):
        """There is no exit and no entry, so those hooks are skipped by design."""
        seen: list[str] = []
        cbs = CallbackRegistry()
        cbs.add("x", lambda ctx, engine: seen.append("exit"))
        cbs.add("e", lambda ctx, engine: seen.append("enter"))

        body = _body()
        body["states"][0]["on_exit"] = ["x"]
        body["states"][0]["on_enter"] = ["e"]
        body["transitions"].append({
            "from": ["Working"], "targets": ["Working"], "udf": "note",
            "trigger": "manual", "action": "note", "allowedRoles": ["r"],
            "internal": True,
        })
        eng = _engine(cbs)
        eng.deploy(body)
        inst = eng.create_instance("Cb").instance
        eng.fire(inst.id, "note", actor="a", roles={"r"})
        eng.close()
        assert seen == []

    def test_its_after_callbacks_do_run_and_their_ctx_persists(self):
        cbs = CallbackRegistry()
        cbs.add("count", lambda ctx, engine: ctx.__setitem__(
            "n", ctx.get("n", 0) + 1
        ))
        body = _body()
        body["transitions"].append({
            "from": ["Working"], "targets": ["Working"], "udf": "note",
            "trigger": "manual", "action": "note", "allowedRoles": ["r"],
            "internal": True, "afterCallbacks": ["count"],
        })
        eng = _engine(cbs)
        eng.deploy(body)
        inst = eng.create_instance("Cb", ctx={"n": 0}).instance

        eng.fire(inst.id, "note", actor="a", roles={"r"})
        eng.fire(inst.id, "note", actor="a", roles={"r"})
        assert eng.get_instance(inst.id).ctx["n"] == 2
        eng.close()

    def test_it_does_not_rearm_timers(self):
        from datetime import datetime, timezone

        from workflow_engine.testing import FakeClock

        clock = FakeClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
        body = {
            "name": "T", "version": 1,
            "states": [
                {"name": "Working", "is_start_state": True},
                {"name": "Done", "is_end_state": True, "outcome": "ok"},
            ],
            "transitions": [
                {"from": ["Working"], "targets": ["Working"], "udf": "note",
                 "trigger": "manual", "action": "note", "allowedRoles": ["r"],
                 "internal": True},
                {"from": ["Working"], "targets": ["Done"], "udf": "go",
                 "trigger": "manual", "action": "finish", "allowedRoles": ["r"]},
                {"from": ["Working"], "targets": ["Done"], "udf": "go",
                 "trigger": "timer", "after": "PT1H"},
            ],
        }
        eng = _engine(CallbackRegistry(), clock=clock)
        eng.deploy(body)
        inst = eng.create_instance("T").instance
        before = eng.timers.pending_for(inst.id)
        assert len(before) == 1

        eng.fire(inst.id, "note", actor="a", roles={"r"})
        after = eng.timers.pending_for(inst.id)
        # same timer, untouched: an internal transition is not an entry
        assert [t.id for t in after] == [t.id for t in before]
        eng.close()
