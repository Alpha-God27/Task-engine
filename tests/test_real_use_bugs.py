"""The bugs that only showed up when the engine was used for real.

The pytest suite runs against in-memory stores and (when a server is present)
PostgreSQL. Driving the example workflows end to end through a real SQLite file
exposed three defects that unit tests never touched:

  1. instance_history.id had no auto-increment on SQLite, so every history INSERT
     failed with NOT NULL
  2. PostgresTimerStore emitted `FOR UPDATE SKIP LOCKED`, which SQLite cannot parse
  3. one unloadable published body blocked every later publish

Each test below pins one of them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from workflow_engine.db import create_db_adapter
from workflow_engine.db.migrations import migrate
from workflow_engine.engine import Engine
from workflow_engine.schema import load_definition
from workflow_engine.udf import UdfRegistry
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore
from workflow_engine.versioning.model import Status

EXAMPLES = Path(__file__).parent.parent / "examples"


def _registry() -> UdfRegistry:
    reg = UdfRegistry()
    for name in ("d_submit", "d_approve", "t_expire"):
        target = {"d_submit": "Review", "d_approve": "Done", "t_expire": "Done"}[name]

        def make(t=target):
            def udf(ctx, engine):
                return t
            return udf
        reg.register(name)(make())
    return reg


DOC = {
    "name": "Doc2", "version": 1,
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Done", "is_end_state": True, "outcome": "ok"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "d_submit",
         "trigger": "manual", "action": "submit", "allowedRoles": ["author"]},
        {"from": ["Review"], "targets": ["Done"], "udf": "d_approve",
         "trigger": "manual", "action": "approve", "allowedRoles": ["reviewer"]},
        {"from": ["Review"], "targets": ["Done"], "udf": "t_expire",
         "trigger": "timer", "after": "P7D"},
    ],
}


@pytest.fixture
def sqlite_db(tmp_path):
    """A real SQLite file, migrated — the store the demo uses."""
    path = tmp_path / "workflow_engine.engine.db"
    adapter = create_db_adapter(f"sqlite:///{path.as_posix()}")
    adapter.connect()
    migrate(adapter)
    yield path, adapter
    adapter.disconnect()


# --------------------------------------------------------------------------
# 1. history id auto-increment on SQLite
# --------------------------------------------------------------------------
class TestSqliteHistoryIds:
    def test_the_history_id_column_auto_assigns_on_sqlite(self, sqlite_db):
        """BigInteger + Identity renders as a non-auto BIGINT on SQLite.

        The DDL inspection lives in `sqlite_ddl.py`: UDF-06 scans a UDF's whole
        module for database imports, and this module registers UDFs, so it must
        not import sqlite3 itself.
        """
        from tests.sqlite_ddl import instance_history_ddl

        path, _ = sqlite_db
        ddl = instance_history_ddl(path)
        # the column must be a plain INTEGER PRIMARY KEY to alias SQLite's rowid
        assert "id INTEGER NOT NULL" in ddl or "id INTEGER" in ddl, ddl
        assert "id BIGINT NOT NULL, " not in ddl

    def test_a_full_flow_writes_history_rows_on_sqlite(self, sqlite_db, monkeypatch):
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        _, adapter = sqlite_db
        eng = Engine.build(
            definitions=PostgresDefinitionStore(adapter),
            store=PostgresInstanceStore(adapter),
            timers=PostgresTimerStore(adapter),
            registry=_registry(),
            loader=load_definition,
        )
        eng.deploy(DOC)
        inst = eng.create_instance("Doc2").instance
        eng.fire(inst.id, "submit", actor="a", roles={"author"})
        eng.fire(inst.id, "approve", actor="b", roles={"reviewer"})

        history = eng.get_history(inst.id)
        assert [h.to_state for h in history] == ["Draft", "Review", "Done"]
        assert all(h.instance_id == inst.id for h in history)


# --------------------------------------------------------------------------
# 2. claiming timers on SQLite
# --------------------------------------------------------------------------
class TestSqliteTimerClaim:
    def test_claim_due_does_not_use_for_update_on_sqlite(self, sqlite_db):
        """`FOR UPDATE SKIP LOCKED` is PostgreSQL-only and is a syntax error here."""
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.instances.timers import Timer
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        _, adapter = sqlite_db
        # a stored instance the timer can point at (the FK is enforced)
        eng = Engine.build(
            definitions=PostgresDefinitionStore(adapter),
            store=PostgresInstanceStore(adapter),
            timers=PostgresTimerStore(adapter),
            registry=_registry(),
            loader=load_definition,
        )
        eng.deploy(DOC)
        inst = eng.create_instance("Doc2").instance

        store = PostgresTimerStore(adapter)
        now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
        store.arm(Timer(
            id="t-1", instance_id=inst.id, workflow="Doc2", workflow_version=1,
            from_state="Review", state_entry="e1", due_at=now - timedelta(hours=1),
            udf="t_expire", targets=("Done",),
        ))
        claimed = store.claim_due(now=now, limit=10, worker_id="w1")
        assert [t.id for t in claimed] == ["t-1"]
        assert claimed[0].status.value == "in_progress"

    def test_a_timer_actually_fires_end_to_end_on_sqlite(self, sqlite_db):
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        _, adapter = sqlite_db

        class Clock:
            def __init__(self):
                self.now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

            def __call__(self):
                return self.now

        clock = Clock()
        eng = Engine.build(
            definitions=PostgresDefinitionStore(adapter),
            store=PostgresInstanceStore(adapter),
            timers=PostgresTimerStore(adapter),
            registry=_registry(),
            clock=clock,
            loader=load_definition,
        )
        eng.deploy(DOC)
        inst = eng.create_instance("Doc2").instance
        eng.fire(inst.id, "submit", actor="a", roles={"author"})
        assert eng.get_instance(inst.id).state == "Review"

        clock.now += timedelta(days=8)
        assert eng.run_scheduler_once().fired == 1
        assert eng.get_instance(inst.id).state == "Done"


# --------------------------------------------------------------------------
# 4. reset() must not emit PostgreSQL-only DDL
# --------------------------------------------------------------------------
class TestResetOnSqlite:
    def test_reset_works_on_sqlite(self, sqlite_db):
        """`DROP TABLE ... CASCADE` is a PostgreSQL syntax error on SQLite."""
        from workflow_engine.db.migrations import reset

        path, adapter = sqlite_db
        result = reset(adapter)
        assert result.to_revision is not None
        # and the schema is usable afterwards
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        eng = Engine.build(
            definitions=PostgresDefinitionStore(adapter),
            store=PostgresInstanceStore(adapter),
            timers=PostgresTimerStore(adapter),
            registry=_registry(),
            loader=load_definition,
        )
        eng.deploy(DOC)
        assert eng.create_instance("Doc2").instance.state == "Draft"


# --------------------------------------------------------------------------
# 3. one corrupt stored body must not block unrelated publishes
# --------------------------------------------------------------------------
class TestCorruptRowResilience:
    def test_a_bad_published_body_does_not_block_an_unrelated_publish(self):
        """Resolving every published body made one bad row shut down publishing."""
        service = DefinitionService(
            InMemoryDefinitionStore(),
            loader=load_definition,
            gate=lambda body, others: [],      # a gate that inspects siblings
        )
        service.save_draft(DOC)
        service.publish(DefinitionRef("Doc2", 1))

        # a row whose body cannot be loaded, as an older version might have left
        store = service._store
        store.insert_draft("Broken", 1, {
            "name": "Broken", "version": 1,
            "states": [{"name": "A", "is_start_state": True},
                       {"name": "B", "is_end_state": True}],
            "transitions": [{"from": ["A"], "targets": ["B"], "udf": "u",
                             "trigger": "timer", "after": "P1D"}],
        }, at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        with store._lock:
            store._rows[("Broken", 1)]["status"] = Status.PUBLISHED
            store._rows[("Broken", 1)]["body"] = {}     # unloadable

        other = {
            "name": "Other", "version": 1,
            "states": [{"name": "A", "is_start_state": True},
                       {"name": "B", "is_end_state": True, "outcome": "ok"}],
            "transitions": [{"from": ["A"], "targets": ["B"], "udf": "u",
                             "trigger": "timer", "after": "P1D"}],
        }
        # publishing an unrelated workflow must still succeed
        service.save_draft(other)
        result = service.publish(DefinitionRef("Other", 1))
        assert [str(p.ref) for p in result.published] == ["Other v1"]
