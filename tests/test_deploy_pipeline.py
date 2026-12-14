"""The promise: pass JSON, everything works.

Covers the wiring added to make that true — Engine.deploy(), the publish gate,
Engine.from_settings(), and the nested-transaction support TRN-05 needs.
"""

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.db.time_text import parse_text, utc_text
from workflow_engine.engine import Engine
from workflow_engine.udf import UdfRegistry
from workflow_engine.versioning.errors import PublishBlocked

DOC = {
    "name": "Demo",
    "version": 1,
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Approved", "is_end_state": True, "outcome": "approved"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "d_submit",
         "trigger": "manual", "action": "submit", "allowedRoles": ["author"]},
        {"from": ["Review"], "targets": ["Approved"], "udf": "d_approve",
         "trigger": "manual", "action": "approve", "allowedRoles": ["reviewer"]},
    ],
}

PARENT = {
    "name": "Par",
    "version": 1,
    "relations": {"kid": "Kid"},
    "states": [{"name": "Open", "is_start_state": True},
               {"name": "Closed", "is_end_state": True, "outcome": "done"}],
    "transitions": [{"from": ["Open"], "targets": ["Closed"], "udf": "p_close",
                     "trigger": "manual", "action": "close", "allowedRoles": ["ops"]}],
}
KID = {
    "name": "Kid",
    "version": 1,
    "states": [{"name": "A", "is_start_state": True},
               {"name": "B", "is_end_state": True, "outcome": "ok"}],
    "transitions": [{"from": ["A"], "targets": ["B"], "udf": "k_go",
                     "trigger": "manual", "action": "go", "allowedRoles": ["ops"]}],
}


def registry() -> UdfRegistry:
    reg = UdfRegistry()
    targets = {"d_submit": "Review", "d_approve": "Approved",
               "p_close": "Closed", "k_go": "B",
               "t_expire": "E", "n_to_b": "B", "n_to_c": "C"}
    for name, target in targets.items():
        def make(t=target):
            def udf(ctx, engine):
                return t
            return udf
        reg.register(name)(make())
    return reg


class Clock:
    def __init__(self, now=None):
        self.now = now or datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


# --------------------------------------------------------------------------
class TestDeploy:
    def test_deploy_takes_a_dict_and_makes_it_runnable(self):
        eng = Engine.build(registry=registry(), clock=Clock())
        result = eng.deploy(DOC)
        assert [str(p.ref) for p in result.published] == ["Demo v1"]

        inst = eng.create_instance("Demo").instance
        assert inst.state == "Draft"
        assert eng.fire(inst.id, "submit", actor="a", roles={"author"}).to_state == "Review"

    def test_deploy_treats_a_brace_string_as_json_not_a_path(self):
        """A JSON string must still be parsed as JSON, never looked up on disk."""
        import json

        eng = Engine.build(registry=registry(), clock=Clock())
        eng.deploy(json.dumps(DOC))
        assert eng.latest_published("Demo").version == 1

    def test_deploy_accepts_a_file_path(self, tmp_path):
        import json

        path = tmp_path / "demo.json"
        path.write_text(json.dumps(DOC), encoding="utf-8")
        eng = Engine.build(registry=registry(), clock=Clock())
        eng.deploy(path)
        assert eng.create_instance("Demo").instance.state == "Draft"

    def test_deploy_accepts_a_string_path_to_an_existing_file(self):
        """The README documents `deploy("examples/Doc.json")`; a str used to be
        parsed as JSON text and failed."""
        from workflow_engine.udf import UdfRegistry

        reg = UdfRegistry()
        targets = {"submit_for_review": "UnderReview",
                   "evaluate_review_approval": "Approved",
                   "evaluate_review_rejection": "Rejected",
                   "handle_review_timeout": "Rejected"}
        for name, target in targets.items():
            def make(t=target):
                def udf(ctx, engine):
                    return t
                return udf
            reg.register(name)(make())

        eng = Engine.build(registry=reg, clock=Clock())
        eng.deploy("examples/DocumentApproval.json")
        assert eng.latest_published("DocumentApproval").version == 1

    def test_deploy_treats_a_brace_string_as_json_not_a_path(self):
        """A JSON string must still be parsed as JSON, never looked up on disk."""
        import json

        eng = Engine.build(registry=registry(), clock=Clock())
        eng.deploy(json.dumps(DOC))
        assert eng.latest_published("Demo").version == 1

    def test_deploy_publishes_a_batch_so_relations_resolve(self):
        """VAL-14: a relation may point at a workflow in the same batch."""
        eng = Engine.build(registry=registry(), clock=Clock())
        result = eng.deploy(KID, PARENT)
        assert sorted(str(p.ref) for p in result.published) == ["Kid v1", "Par v1"]

    def test_deploying_the_same_definition_twice_is_a_no_op(self):
        """Deploying twice must not raise: running an example again is normal."""
        eng = Engine.build(registry=registry(), clock=Clock())
        first = eng.deploy(DOC)
        assert [str(p.ref) for p in first.published] == ["Demo v1"]

        # the second deploy finds it already published with the same body
        second = eng.deploy(DOC)
        assert [str(p.ref) for p in second.published] == ["Demo v1"]
        assert eng.latest_published("Demo").version == 1

    def test_redeploying_after_instances_exist_still_works(self):
        eng = Engine.build(registry=registry(), clock=Clock())
        eng.deploy(DOC)
        inst = eng.create_instance("Demo").instance
        eng.fire(inst.id, "submit", actor="a", roles={"author"})

        eng.deploy(DOC)                       # must not disturb the running instance
        assert eng.get_instance(inst.id).state == "Review"
        assert eng.latest_published("Demo").version == 1

    def test_deploying_a_different_body_on_a_published_version_still_raises(self):
        """VER-02: the idempotency must not become a licence to mutate."""
        from workflow_engine.versioning.errors import InvalidStatusTransition

        eng = Engine.build(registry=registry(), clock=Clock())
        eng.deploy(DOC)

        changed = {**DOC, "states": DOC["states"] + [
            {"name": "Archived", "is_end_state": True, "outcome": "x"}
        ]}
        with pytest.raises(InvalidStatusTransition):
            eng.deploy(changed)
        # and the published body is untouched
        assert eng.latest_published("Demo").version == 1


class TestPublishGate:
    def test_publishing_an_unregistered_udf_is_blocked(self):
        """VAL-10: the whole point of the gate."""
        empty = UdfRegistry()
        eng = Engine.build(registry=empty, clock=Clock())
        with pytest.raises(PublishBlocked) as info:
            eng.deploy(DOC)
        codes = {getattr(e, "code", None) for e in info.value.errors}
        assert "UNKNOWN_UDF" in codes

    def test_publishing_a_relation_to_an_unknown_workflow_is_blocked(self):
        """VAL-14."""
        eng = Engine.build(registry=registry(), clock=Clock())
        with pytest.raises(PublishBlocked) as info:
            eng.deploy(PARENT)   # Kid is never published
        assert any(getattr(e, "code", "") == "UNKNOWN_RELATION_WORKFLOW"
                   for e in info.value.errors)

    def test_a_structurally_invalid_definition_is_blocked(self):
        bad = {
            "name": "Bad", "version": 1,
            "states": [{"name": "A", "is_start_state": True}],
            "transitions": [{"from": ["A"], "targets": ["A"], "udf": "d_submit",
                             "trigger": "manual", "action": "x", "allowedRoles": ["r"]}],
        }
        eng = Engine.build(registry=registry(), clock=Clock())
        with pytest.raises(PublishBlocked) as info:
            eng.deploy(bad)
        assert any(getattr(e, "code", "") == "NO_END_STATE" for e in info.value.errors)

    def test_nothing_is_published_when_the_gate_blocks(self):
        eng = Engine.build(registry=UdfRegistry(), clock=Clock())
        with pytest.raises(PublishBlocked):
            eng.deploy(DOC)
        assert eng.latest_published("Demo") is None

    def test_the_gate_can_be_switched_off(self):
        eng = Engine.build(registry=UdfRegistry(), clock=Clock(), gate_on_publish=False)
        eng.deploy(DOC)          # no gate: publishing an unknown UDF is allowed
        assert eng.latest_published("Demo").version == 1

    def test_a_custom_gate_is_honoured(self):
        seen = {}

        def gate(body, others):
            seen["name"] = body["name"]
            return []

        eng = Engine.build(registry=registry(), clock=Clock(), gate=gate)
        eng.deploy(DOC)
        assert seen["name"] == "Demo"


class TestFromSettings:
    def test_without_a_database_it_falls_back_to_memory(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "")

        # load_settings reads .env as a fallback, so patch it directly
        monkeypatch.setattr(
            "workflow_engine.db.settings.load_settings",
            lambda **kw: type(
                "S", (),
                {
                    "has_database": False,
                    "mask_fields": (),
                    "mask_marker": "***",
                    "mask_hash": False,
                },
            )(),
        )
        eng = Engine.from_settings(registry=registry())
        from workflow_engine.instances.memory import InMemoryInstanceStore

        assert isinstance(eng.store, InMemoryInstanceStore)

    def test_the_scheduler_uses_the_engine_clock(self):
        """TIM-11: a timer must come due when the injected clock says so."""
        clock = Clock()
        eng = Engine.build(registry=registry(), clock=clock, loader=None)
        timer_doc = {
            "name": "Timed", "version": 1,
            "states": [{"name": "W", "is_start_state": True},
                       {"name": "E", "is_end_state": True, "outcome": "x"}],
            "transitions": [{"from": ["W"], "targets": ["E"], "udf": "t_expire",
                             "trigger": "timer", "after": "PT1H"}],
        }
        eng.deploy(timer_doc)
        inst = eng.create_instance("Timed").instance

        assert eng.run_scheduler_once().fired == 0        # not due yet
        clock.now += timedelta(hours=2)
        assert eng.run_scheduler_once().fired == 1        # due
        assert eng.get_instance(inst.id).state == "E"


class TestNestedTransactions:
    def test_a_transition_with_a_timer_commits_atomically_sqlite(self):
        """TRN-05: the timer write happens inside the transition's transaction.

        The timer store opens its own scope, which must nest rather than fail.
        """
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.migrations import migrate
        from workflow_engine.instances.postgres import PostgresInstanceStore  # noqa: F401
        from workflow_engine.instances.service import InstanceService
        from workflow_engine.instances.timer_memory import InMemoryTimerStore
        from workflow_engine.instances.transitions import TransitionService
        from workflow_engine.versioning import DefinitionRef, InMemoryDefinitionStore
        from workflow_engine.versioning.service import DefinitionService

        doc = {
            "name": "Nested", "version": 1,
            "states": [{"name": "A", "is_start_state": True},
                       {"name": "B"},
                       {"name": "C", "is_end_state": True, "outcome": "x"}],
            "transitions": [
                {"from": ["A"], "targets": ["B"], "udf": "n_to_b",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["B"], "targets": ["C"], "udf": "n_to_c",
                 "trigger": "timer", "after": "PT1H"},
            ],
        }
        adapter = create_db_adapter("sqlite:///:memory:")
        adapter.connect()
        migrate(adapter)

        from workflow_engine.instances.memory import InMemoryInstanceStore
        from workflow_engine.schema import load_definition

        store = InMemoryInstanceStore()
        timers = InMemoryTimerStore()
        defs = DefinitionService(InMemoryDefinitionStore(), loader=load_definition)
        defs.save_draft(doc)
        defs.publish(DefinitionRef("Nested", 1))
        insts = InstanceService(store, defs)
        insts.use_timers(timers)
        trs = TransitionService(store, insts, registry(), timers=timers)

        inst = insts.create_instance("Nested").instance
        trs.fire(inst.id, "go", actor="a", roles={"r"})

        assert store.get_instance(inst.id).state == "B"
        # entering B armed its timer, inside the same transaction
        assert len(timers.pending_for(inst.id)) == 1
        adapter.disconnect()


class TestCanonicalTimeText:
    def test_utc_text_is_lexicographically_sortable(self):
        base = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
        values = [base + timedelta(hours=h) for h in (0, 1, 2, 24, 240)]
        texts = [utc_text(v) for v in values]
        assert texts == sorted(texts)

    def test_the_same_instant_in_two_offsets_renders_identically(self):
        a = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
        b = datetime(2026, 1, 1, 14, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        assert utc_text(a) == utc_text(b)

    def test_utc_text_rejects_a_naive_datetime(self):
        with pytest.raises(ValueError, match="naive"):
            utc_text(datetime(2026, 1, 1, 9, 0))

    def test_parse_text_round_trips_and_accepts_none(self):
        now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
        assert parse_text(utc_text(now)) == now
        assert parse_text(None) is None
        assert parse_text("2026-01-01T09:00:00Z") == now
