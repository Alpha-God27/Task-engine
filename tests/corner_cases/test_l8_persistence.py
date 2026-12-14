"""Level 8: persistence, audit and security (8.1 – 8.10)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from workflow_engine.instances.model import thaw

from tests.corner_cases.harness import (
    FakeClock,
    build_engine,
    definition,
    registry_with,
)


# ===========================================================================
# 8.1 — the application role cannot rewrite history
# ===========================================================================
class Test_8_1_HistoryIsProtected:
    def test_update_and_delete_on_history_are_blocked(self, db_adapter):
        """PER-08. On PostgreSQL this is the trigger plus (in production) the
        grants; on SQLite only the trigger exists, and it is not installed."""
        from workflow_engine.db.errors import DatabaseError
        from workflow_engine.db.migrations import migrate

        migrate(db_adapter)
        db_adapter.execute(
            "INSERT INTO workflow_definition (name, version, status, body, "
            "created_at, updated_at, published_at) VALUES ('H', 1, 'published', "
            "'{}', 't', 't', 't')"
        )
        db_adapter.execute(
            "INSERT INTO workflow_instance (id, workflow, workflow_version, state, "
            "ctx, state_entered_at, created_at, updated_at) "
            "VALUES ('i1', 'H', 1, 'A', '{}', 't', 't', 't')"
        )
        db_adapter.execute(
            "INSERT INTO instance_history (instance_id, from_state, to_state, "
            "trigger_name, actor, ctx, occurred_at) "
            "VALUES ('i1', NULL, 'A', 'create', 't', '{}', 't')"
        )

        if db_adapter.dialect == "sqlite":
            pytest.skip("SQLite has no PL/pgSQL triggers; PER-08 is PostgreSQL-only")

        with pytest.raises(DatabaseError):
            db_adapter.execute("UPDATE instance_history SET actor = 'mallory'")
        with pytest.raises(DatabaseError):
            db_adapter.execute("DELETE FROM instance_history")


# ===========================================================================
# 8.2 – 8.5 — what a history row records
# ===========================================================================
class Test_8_2_8_5_HistoryContent:
    def _engine(self):
        clock = FakeClock()
        eng = build_engine(
            registry_with(to_end="Z", go="B", finish="E", on_child="Closed",
                          close_par="Closed", kid_go="End"),
            clock=clock,
        )
        return eng, clock

    def test_every_manual_transition_writes_one_row_with_all_fields(self):
        eng, clock = self._engine()
        body = definition(
            "F", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("F").instance
        eng.fire(inst.id, "go", actor="alice", roles={"r"},
                 idempotency_key="k-1", inputs={"why": "test"})

        rows = eng.get_history(inst.id)
        assert len(rows) == 2
        move = rows[-1]
        assert move.from_state == "A" and move.to_state == "Z"
        assert move.trigger == "manual" and move.actor == "alice"
        assert move.action == "go" and move.udf == "to_end"
        assert move.idempotency_key == "k-1"
        assert thaw(move.inputs) == {"why": "test"}
        assert move.at == clock()

    def test_a_timer_transition_writes_one_row(self):
        eng, clock = self._engine()
        body = definition(
            "T", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("T").instance
        clock.advance(hours=2)
        eng.run_scheduler_once()

        rows = eng.get_history(inst.id)
        assert len(rows) == 2
        assert rows[-1].trigger == "timer" and rows[-1].actor == "system"

    def test_failed_attempts_never_appear_in_history(self):
        from workflow_engine.udf.errors import TransitionRejected
        from tests.corner_cases.harness import udf_library

        reg2 = udf_library()[0]
        eng = build_engine(reg2)
        eng.deploy(definition(
            "Bad", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "raises",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        ))
        inst = eng.create_instance("Bad").instance
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"r"})

        assert len(eng.get_history(inst.id)) == 1        # only the create row
        assert len(eng.list_failed_attempts()) == 1

    def test_a_very_long_error_is_stored_safely(self):
        from workflow_engine.udf.errors import TransitionRejected
        from tests.corner_cases.harness import udf_library

        reg2 = udf_library()[0]
        eng = build_engine(reg2)
        eng.deploy(definition(
            "Long", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "raises_weird",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        ))
        inst = eng.create_instance("Long").instance
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"r"})

        row = eng.list_failed_attempts()[0]
        assert len(row.error) >= 10_000


# ===========================================================================
# 8.3 — history order
# ===========================================================================
class Test_8_3_Order:
    def test_history_with_identical_timestamps_still_orders_by_sequence(self):
        clock = FakeClock()          # frozen: every row shares one timestamp
        eng = build_engine(registry_with(ok="Z", go="B", finish="Z"), clock=clock)
        body = definition(
            "Seq", states=[
                {"name": "A", "is_start_state": True},
                {"name": "B"},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["B"], "udf": "go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["B"], "targets": ["Z"], "udf": "finish",
                 "trigger": "manual", "action": "finish", "allowedRoles": ["r"]},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Seq").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})
        eng.fire(inst.id, "finish", actor="a", roles={"r"})

        rows = eng.get_history(inst.id)
        assert [r.to_state for r in rows] == ["A", "B", "Z"]
        assert len({r.at for r in rows}) == 1, "all rows share one timestamp"
        for prev, cur in zip(rows, rows[1:]):
            assert cur.from_state == prev.to_state


# ===========================================================================
# 8.6 — the indexes a query needs
# ===========================================================================
class Test_8_6_Indexes:
    def test_the_indexes_for_the_hot_queries_exist(self, db_adapter):
        from workflow_engine.db.migrations import migrate

        migrate(db_adapter)
        if db_adapter.dialect == "sqlite":
            rows = db_adapter.fetch_all(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
            names = {r["name"] for r in rows}
        else:
            rows = db_adapter.fetch_all(
                "SELECT indexname AS name FROM pg_indexes WHERE schemaname='public'"
            )
            names = {r["name"] for r in rows}

        for expected in ("workflow_instance_parent", "workflow_instance_workflow_state",
                         "state_timer_due", "workflow_instance_run",
                         "instance_history_run"):
            assert expected in names, f"missing index {expected}"


# ===========================================================================
# 8.7 / 8.8 — migrations and retention
# ===========================================================================
class Test_8_7_8_8_MigrationsAndRetention:
    def test_migrations_are_idempotent(self, db_adapter):
        from workflow_engine.db.migrations import current, latest_revision, migrate

        migrate(db_adapter)
        first = current(db_adapter)
        migrate(db_adapter)
        assert current(db_adapter) == first == latest_revision()

    def test_retention_keeps_rows_and_nulls_the_snapshot(self):
        clock = FakeClock()
        eng = build_engine(
            registry_with(to_end="Z"), clock=clock, history_retention_days=30
        )
        body = definition(
            "R", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("R", ctx={"secret": "x"}).instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})

        clock.advance(days=40)
        redacted = eng.redact_history()
        assert redacted == 2

        rows = eng.get_history(inst.id)
        assert len(rows) == 2, "rows are kept"
        assert all(r.redacted for r in rows)
        assert all(thaw(r.ctx) == {} for r in rows)
        assert rows[0].to_state == "A" and rows[1].to_state == "Z"

    def test_the_retention_boundary_is_exclusive_of_the_window(self):
        clock = FakeClock()
        eng = build_engine(
            registry_with(to_end="Z"), clock=clock, history_retention_days=30
        )
        body = definition(
            "B", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        )
        eng.deploy(body)
        eng.create_instance("B").instance

        clock.advance(days=30)          # exactly at the window
        assert eng.redact_history() == 0, "exactly N days old is NOT past the window"

        clock.advance(seconds=1)
        assert eng.redact_history() == 1


# ===========================================================================
# 8.10 — UTC storage
# ===========================================================================
class Test_8_10_Utc:
    def test_all_stored_timestamps_are_utc(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        body = definition(
            "U", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("U").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})

        got = eng.get_instance(inst.id)
        for when in (got.created_at, got.updated_at, got.state_entered_at):
            assert when.utcoffset() == timedelta(0)
        for row in eng.get_history(inst.id):
            assert row.at.utcoffset() == timedelta(0)

    def test_a_naive_datetime_is_rejected_at_the_model(self):
        from datetime import datetime

        from workflow_engine.instances.errors import InvalidInstance
        from workflow_engine.instances.model import Instance

        with pytest.raises(InvalidInstance):
            Instance(id="x", workflow="W", workflow_version=1, state="A",
                     ctx={}, state_entered_at=datetime(2026, 1, 1),
                     created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1))
