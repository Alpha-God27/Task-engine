"""T-08 / OPS-03: one structured record per transition attempt, no ctx."""

from __future__ import annotations

import logging

import pytest

from workflow_engine import Engine, NotAuthorized, UdfRegistry
from workflow_engine.testing import FakeClock, fixed_registry, make_definition

LOGGER = "workflow_engine.fire"


def _records(caplog):
    return [r for r in caplog.records if r.name == LOGGER]


def _payload(record):
    return record.workflow_engine


class TestFireLogs:
    def test_success_writes_one_record_without_ctx(self, caplog):
        caplog.set_level(logging.INFO)
        caplog.set_level(logging.INFO, logger=LOGGER)
        engine = Engine.build(registry=fixed_registry(go="Done"))
        try:
            engine.deploy(make_definition("Logged"))
            inst = engine.create_instance("Logged", ctx={"secret": "s"}).instance
            engine.fire(inst.id, "go", actor="alice", roles={"user"})

            records = _records(caplog)
            assert len(records) == 1
            data = _payload(records[0])
            assert data["instance_id"] == inst.id
            assert data["workflow"] == "Logged"
            assert data["action"] == "go"
            assert data["trigger"] == "manual"
            assert data["actor"] == "alice"
            assert data["from_state"] == "Start"
            assert data["to_state"] == "Done"
            assert data["udf"] == "go"
            assert data["result"] == "ok"
            assert data["idempotent_replay"] is False
            assert data["duration_ms"] >= 0
            assert "secret" not in str(data)
        finally:
            engine.close()

    def test_role_refusal_is_one_warning(self, caplog):
        caplog.set_level(logging.WARNING)
        caplog.set_level(logging.WARNING, logger=LOGGER)
        engine = Engine.build(registry=fixed_registry(go="Done"))
        try:
            engine.deploy(make_definition("Denied"))
            inst = engine.create_instance("Denied").instance
            with pytest.raises(NotAuthorized):
                engine.fire(inst.id, "go", actor="eve", roles={"other"})
            records = _records(caplog)
            assert len(records) == 1
            assert _payload(records[0])["result"] == "rejected"
            assert _payload(records[0])["error_code"] == "NotAuthorized"
        finally:
            engine.close()

    def test_udf_exception_is_one_error(self, caplog):
        caplog.set_level(logging.WARNING)
        caplog.set_level(logging.WARNING, logger=LOGGER)
        reg = UdfRegistry()

        @reg.register("boomer")
        def boomer(ctx, engine):
            raise RuntimeError("nope")

        engine = Engine.build(registry=reg)
        try:
            engine.deploy(make_definition("Boom", transitions=[{
                "from": ["Start"], "targets": ["Done"], "udf": "boomer",
                "trigger": "manual", "action": "go", "allowedRoles": ["user"],
            }]))
            inst = engine.create_instance("Boom").instance
            with pytest.raises(Exception):
                engine.fire(inst.id, "go", actor="a", roles={"user"})
            records = _records(caplog)
            assert len(records) == 1
            assert _payload(records[0])["result"] == "failed"
        finally:
            engine.close()

    def test_replay_is_logged_with_the_flag(self, caplog):
        caplog.set_level(logging.INFO)
        caplog.set_level(logging.INFO, logger=LOGGER)
        engine = Engine.build(registry=fixed_registry(go="Done"))
        try:
            engine.deploy(make_definition("Replay"))
            inst = engine.create_instance("Replay").instance
            engine.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k")
            replay = engine.fire(
                inst.id, "go", actor="a", roles={"user"}, idempotency_key="k"
            )
            assert replay.replayed is True
            records = _records(caplog)
            assert len(records) == 2
            assert _payload(records[-1])["idempotent_replay"] is True
        finally:
            engine.close()

    def test_timer_fire_is_logged_once(self, caplog):
        clock = FakeClock()
        caplog.set_level(logging.INFO)
        caplog.set_level(logging.INFO, logger=LOGGER)
        engine = Engine.build(
            registry=fixed_registry(timeout="Expired"), clock=clock
        )
        try:
            engine.deploy({
                "name": "TimerLog", "version": 1,
                "states": [
                    {"name": "Waiting", "is_start_state": True},
                    {"name": "Expired", "is_end_state": True, "outcome": "expired"},
                ],
                "transitions": [{
                    "from": ["Waiting"], "targets": ["Expired"], "udf": "timeout",
                    "trigger": "timer", "after": "PT1H",
                }],
            })
            engine.create_instance("TimerLog")
            clock.advance(hours=2)
            engine.run_scheduler_once()
            records = _records(caplog)
            timer_records = [
                r for r in records if _payload(r)["trigger"] == "timer"
            ]
            assert len(timer_records) == 1
            assert _payload(timer_records[0])["result"] == "ok"
        finally:
            engine.close()

    def test_child_event_is_logged_once_per_instance(self, caplog):
        caplog.set_level(logging.INFO)
        caplog.set_level(logging.INFO, logger=LOGGER)
        engine = Engine.build(registry=fixed_registry(go="Done", on_child="Ready"))
        try:
            engine.deploy(
                {
                    "name": "Child", "version": 1,
                    "states": [
                        {"name": "Start", "is_start_state": True},
                        {"name": "Done", "is_end_state": True, "outcome": "done"},
                    ],
                    "transitions": [{
                        "from": ["Start"], "targets": ["Done"], "udf": "go",
                        "trigger": "manual", "action": "go", "allowedRoles": ["user"],
                    }],
                },
                {
                    "name": "Parent", "version": 1,
                    "relations": {"kid": "Child"},
                    "states": [
                        {"name": "Watching", "is_start_state": True},
                        {"name": "Ready", "is_end_state": True, "outcome": "ready"},
                    ],
                    "transitions": [{
                        "from": ["Watching"], "targets": ["Ready"], "udf": "on_child",
                        "trigger": "child-event", "relation": "kid",
                    }],
                },
            )
            parent = engine.create_instance("Parent").instance
            child = engine.create_instance(
                "Child", parent_id=parent.id, relation="kid"
            ).instance
            engine.fire(child.id, "go", actor="a", roles={"user"})

            triggers = [_payload(r)["trigger"] for r in _records(caplog)]
            assert triggers.count("manual") == 1
            assert triggers.count("child-event") == 1
        finally:
            engine.close()

    def test_a_raising_log_handler_never_breaks_a_fire(self):
        class BadHandler(logging.Handler):
            def emit(self, record):  # noqa: D401 - deliberately broken
                raise RuntimeError("log sink is down")

        logger = logging.getLogger(LOGGER)
        handler = BadHandler()
        logger.addHandler(handler)
        engine = Engine.build(registry=fixed_registry(go="Done"))
        try:
            engine.deploy(make_definition("LogSafe"))
            inst = engine.create_instance("LogSafe").instance
            result = engine.fire(inst.id, "go", actor="a", roles={"user"})
            assert result.to_state == "Done"
            assert engine.get_instance(inst.id).state == "Done"
        finally:
            logger.removeHandler(handler)
            engine.close()
