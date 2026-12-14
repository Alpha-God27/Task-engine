"""Section 9 (PER-01..PER-08): persistence and audit.

These tests pin the audit guarantees that the schema alone does not give you:
that every state change leaves a history row (including the ones the engine
makes on its own behalf), that caller inputs are recorded, and that PER-07
retention redacts snapshots without ever removing a row.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.engine import Engine
from workflow_engine.udf import UdfRegistry

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def registry() -> UdfRegistry:
    reg = UdfRegistry()

    @reg.register("d_review")
    def _review(ctx, engine):
        return "Review"

    @reg.register("d_done")
    def _done(ctx, engine):
        return "Done"

    return reg


DOC = {
    "name": "Doc", "version": 1,
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Done", "is_end_state": True, "outcome": "approved"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "d_review",
         "trigger": "manual", "action": "submit", "allowedRoles": ["author"]},
        {"from": ["Review"], "targets": ["Done"], "udf": "d_done",
         "trigger": "manual", "action": "approve", "allowedRoles": ["reviewer"]},
    ],
}


@pytest.fixture
def eng():
    clock = Clock()
    e = Engine.build(registry=registry(), clock=clock)
    e.deploy(DOC)
    e._test_clock = clock
    return e


class TestHistoryCoversEveryStateChange:
    """PER-02: a state change with no history row is an unauditable change."""

    def test_a_manual_move_writes_one_row(self, eng):
        inst = eng.create_instance("Doc").instance
        eng.fire(inst.id, "submit", actor="alice", roles={"author"})
        history = eng.get_history(inst.id)
        assert len(history) == 2                      # create + submit
        assert history[1].trigger == "manual"
        assert history[1].from_state == "Draft" and history[1].to_state == "Review"
        assert history[1].action == "submit" and history[1].actor == "alice"

    def test_the_caller_inputs_are_recorded_on_the_row(self, eng):
        """PER-02: the row records the data that drove the move."""
        inst = eng.create_instance("Doc").instance
        eng.fire(
            inst.id, "submit", actor="alice", roles={"author"},
            inputs={"comment": "looks fine", "priority": 2},
        )
        row = eng.get_history(inst.id)[1]
        from workflow_engine.instances.model import thaw

        assert thaw(row.inputs) == {"comment": "looks fine", "priority": 2}

    def test_inputs_are_not_written_into_ctx(self, eng):
        """inputs are audit metadata only; the UDF's world (ctx) is untouched."""
        inst = eng.create_instance("Doc", ctx={"title": "t"}).instance
        eng.fire(inst.id, "submit", actor="alice", roles={"author"}, inputs={"comment": "x"})
        from workflow_engine.instances.model import thaw

        assert thaw(eng.get_instance(inst.id).ctx) == {"title": "t"}

    def test_a_replay_does_not_add_a_second_row(self, eng):
        """TRN-04: a repeated key returns the earlier result and writes nothing."""
        inst = eng.create_instance("Doc").instance
        eng.fire(inst.id, "submit", actor="alice", roles={"author"}, idempotency_key="k1")
        eng.fire(inst.id, "submit", actor="alice", roles={"author"}, idempotency_key="k1")
        assert len(eng.get_history(inst.id)) == 2


class TestParentChildEventIsAudited:
    """The gap: a parent moved by a child event used to leave no history row."""

    PARENT = {
        "name": "Req", "version": 1,
        "relations": {"application": "App"},
        "states": [
            {"name": "Open", "is_start_state": True},
            {"name": "Screening"},
            {"name": "Closed", "is_end_state": True, "outcome": "closed"},
        ],
        "transitions": [
            {"from": ["Open"], "targets": ["Screening"], "udf": "p_start",
             "trigger": "manual", "action": "start", "allowedRoles": ["hr"]},
            {"from": ["Screening"], "targets": ["Closed"], "udf": "p_close",
             "trigger": "child-event", "relation": "application"},
        ],
    }
    CHILD = {
        "name": "App", "version": 1,
        "states": [
            {"name": "New", "is_start_state": True},
            {"name": "Failed", "is_end_state": True, "outcome": "failed"},
        ],
        "transitions": [
            {"from": ["New"], "targets": ["Failed"], "udf": "c_reject",
             "trigger": "manual", "action": "reject", "allowedRoles": ["recruiter"]},
        ],
    }

    def test_a_child_event_on_the_parent_writes_a_history_row(self):
        reg = UdfRegistry()

        @reg.register("p_start")
        def _p_start(ctx, engine):
            return "Screening"

        @reg.register("p_close")
        def _p_close(ctx, engine):
            return "Closed"

        @reg.register("c_reject")
        def _c_reject(ctx, engine):
            return "Failed"

        clock = Clock()
        e = Engine.build(registry=reg, clock=clock)
        e.deploy(self.PARENT, self.CHILD)

        parent = e.create_instance("Req").instance
        e.fire(parent.id, "start", actor="hr", roles={"hr"})
        before = len(e.get_history(parent.id))

        child = e.create_instance("App", parent_id=parent.id, relation="application").instance
        e.fire(child.id, "reject", actor="recr", roles={"recruiter"})

        assert e.get_instance(parent.id).state == "Closed"
        history = e.get_history(parent.id)
        assert len(history) == before + 1, "the parent's child-event move must be audited"
        last = history[-1]
        assert last.trigger == "child-event"
        assert last.from_state == "Screening" and last.to_state == "Closed"
        assert last.udf == "p_close"


class TestRetentionRedactsSnapshots:
    """PER-07: configurable retention, implemented WITHOUT deleting rows."""

    def test_redaction_keeps_rows_and_clears_only_the_snapshot(self, eng):
        clock = eng._test_clock
        inst = eng.create_instance("Doc", ctx={"title": "secret"}).instance
        eng.fire(inst.id, "submit", actor="alice", roles={"author"})

        # move the clock forward beyond the window, then redact
        clock.now = T0 + timedelta(days=40)
        redacted = eng.redact_history(older_than_days=30)
        assert redacted == 2

        from workflow_engine.instances.model import thaw

        history = eng.get_history(inst.id)
        assert len(history) == 2, "redaction must never remove a row"
        for row in history:
            assert thaw(row.ctx) == {}
            assert row.redacted is True
        # the audit columns survive
        assert history[1].from_state == "Draft" and history[1].to_state == "Review"
        assert history[1].action == "submit" and history[1].trigger == "manual"

    def test_a_recent_snapshot_is_not_redacted(self, eng):
        inst = eng.create_instance("Doc").instance
        assert eng.redact_history(older_than_days=30) == 0
        from workflow_engine.instances.model import thaw

        assert thaw(eng.get_history(inst.id)[0].ctx) is not None

    def test_no_window_configured_means_no_redaction(self, eng):
        """A None window is 'keep forever': redact_history is a no-op."""
        assert eng.history_retention_days is None
        assert eng.redact_history() == 0


class TestDraftRevisions:
    """Draft edits used to be invisible; every write to a draft is now a revision."""

    def test_saving_a_draft_twice_records_both_bodies(self):
        # a fresh engine: the shared fixture has already published Doc v1
        e = Engine.build(registry=registry(), clock=Clock())
        e.save_draft(DOC)
        edited = {
            **DOC,
            "states": DOC["states"] + [{"name": "Archived", "is_end_state": True, "outcome": "x"}],
        }
        e.save_draft(edited)

        revisions = e.list_draft_revisions("Doc", 1)
        assert len(revisions) == 2, "each draft write must be recorded"
        assert [r.revision for r in revisions] == [1, 2]
        # the first body did not have the extra state, the second does
        first_states = [s["name"] for s in revisions[0].body["states"]]
        second_states = [s["name"] for s in revisions[1].body["states"]]
        assert "Archived" not in first_states
        assert "Archived" in second_states

    def test_a_version_with_no_revisions_returns_an_empty_list(self, eng):
        assert eng.list_draft_revisions("Nope", 1) == []
