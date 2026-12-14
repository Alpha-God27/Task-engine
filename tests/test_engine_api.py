"""The four audit fixes: PAR-02 state check, UDF-08/09 adapter, API-02/TIM-13
names, and the .env-driven wiring.
"""

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.db.settings import load_settings
from workflow_engine.instances import (
    InMemoryInstanceStore,
    InMemoryTimerStore,
    InstanceService,
    ParentHasLiveChildren,
    ParentNotActive,
    TransitionService,
)
from workflow_engine.instances.live import LiveInstances
from workflow_engine.schema import load_definition
from workflow_engine.udf.errors import MissingUdfError
from workflow_engine.udf.registry import UdfRegistry
from workflow_engine.udf.usage import udf_usage_report, verify_live_udfs
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

CHILD = {
    "name": "Child", "version": 1,
    "states": [{"name": "C1", "is_start_state": True},
               {"name": "C2", "is_end_state": True, "outcome": "ok"}],
    "transitions": [{"from": ["C1"], "targets": ["C2"], "udf": "cgo",
                     "trigger": "manual", "action": "cgo", "allowedRoles": ["r"]}],
}
PARENT = {
    "name": "Parent", "version": 1,
    "relations": {"kid": "Child"},
    "states": [{"name": "P1", "is_start_state": True},
               {"name": "P2", "is_end_state": True, "outcome": "ok"}],
    "transitions": [{"from": ["P1"], "targets": ["P2"], "udf": "pgo",
                     "trigger": "manual", "action": "pgo", "allowedRoles": ["r"]}],
}


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def default_registry() -> UdfRegistry:
    reg = UdfRegistry()

    @reg.register("cgo")
    def cgo(ctx, engine):
        return "C2"

    @reg.register("pgo")
    def pgo(ctx, engine):
        return "P2"

    return reg


def build(bodies=(CHILD, PARENT), registry=None):
    store = InMemoryInstanceStore()
    timers = InMemoryTimerStore()
    clock = Clock()
    defs = DefinitionService(InMemoryDefinitionStore(), clock=clock, loader=load_definition)
    # a caller-supplied registry is used as-is; the default is built fresh so
    # two tests never share UDF names
    reg = registry if registry is not None else default_registry()

    # Publish as a batch: PARENT.relations points at CHILD, and VAL-14 allows a
    # relation to a workflow in the same publish batch but not to a bare name.
    for body in bodies:
        defs.save_draft(body)
    defs.publish(*[DefinitionRef(b["name"], b["version"]) for b in bodies])

    insts = InstanceService(store, defs, clock=clock)
    insts.use_timers(timers)
    trs = TransitionService(store, insts, reg, clock=clock, timers=timers)
    return store, insts, trs, defs, reg, timers


# --------------------------------------------------------------------------
class TestPar02ParentMustAllowChildren:
    def test_a_terminal_parent_refuses_new_children(self):
        store, insts, trs, _, _, _ = build()
        parent = insts.create_instance("Parent").instance
        trs.fire(parent.id, "pgo", actor="a", roles={"r"})
        assert store.get_instance(parent.id).state == "P2"

        with pytest.raises(ParentNotActive, match="terminal state"):
            insts.create_instance("Child", parent_id=parent.id, relation="kid")

    def test_a_live_parent_still_accepts_children(self):
        store, insts, trs, _, _, _ = build()
        parent = insts.create_instance("Parent").instance
        child = insts.create_instance("Child", parent_id=parent.id, relation="kid").instance
        assert child.parent_id == parent.id

    def test_the_same_rule_applies_through_a_udf(self):
        """PAR-02: the backend goes via InstanceService, so a UDF cannot bypass it.

        PAR-09 UPDATE: a parent may no longer finish while a child is live, so the
        UDF must finish the child first. That keeps the point of this test — the
        UDF goes through the same rules as a caller — while respecting PAR-09.
        """
        reg = UdfRegistry()

        @reg.register("cgo")
        def cgo(ctx, engine):
            return "C2"

        @reg.register("pgo")
        def pgo(ctx, engine):
            engine.create_child("kid")
            # PAR-09: cancel the child before the parent ends, in the same UDF
            # ('cgo' is the child's own action, so it reaches its end state)
            engine.cancel_children("kid", action="cgo")
            return "P2"

        store, insts, trs, _, _, _ = build(registry=reg)
        parent = insts.create_instance("Parent").instance
        trs.fire(parent.id, "pgo", actor="a", roles={"r"})
        assert store.get_instance(parent.id).state == "P2"
        assert len(insts.get_children(parent.id, "kid")) == 1

        # now the parent is terminal, so a second child is refused
        with pytest.raises(Exception):
            insts.create_instance("Child", parent_id=parent.id, relation="kid")

    def test_a_udf_cannot_finish_a_parent_with_a_live_child(self):
        """PAR-09: the rule holds when the UDF does NOT cancel first."""
        reg = UdfRegistry()

        @reg.register("cgo")
        def cgo(ctx, engine):
            return "C2"

        @reg.register("pgo_leave_live")
        def pgo_leave_live(ctx, engine):
            engine.create_child("kid")          # left running on purpose
            return "P2"

        bodies = (
            CHILD,
            {**PARENT, "transitions": [
                {"from": ["P1"], "targets": ["P2"], "udf": "pgo_leave_live",
                 "trigger": "manual", "action": "pgo", "allowedRoles": ["r"]},
            ]},
        )
        store, insts, trs, _, _, _ = build(bodies=bodies, registry=reg)
        parent = insts.create_instance("Parent").instance

        with pytest.raises(ParentHasLiveChildren):
            trs.fire(parent.id, "pgo", actor="a", roles={"r"})
        # nothing moved, and the child was rolled back with it
        assert store.get_instance(parent.id).state == "P1"
        assert insts.get_children(parent.id, "kid") == []


# --------------------------------------------------------------------------
class TestUdf0809LiveAdapter:
    def test_udf_08_report_counts_udfs_of_live_instances(self):
        store, insts, trs, defs, reg, _ = build()
        insts.create_instance("Parent")          # non-terminal

        live = LiveInstances(store, defs)
        counts = live.live_instance_counts()
        assert counts == {("Parent", 1): 1}

        report = udf_usage_report(reg, live)
        assert [u.udf for u in report] == ["pgo"]
        assert report[0].registered is True
        assert report[0].total_instances == 1

    def test_udf_08_terminal_instances_are_not_counted(self):
        store, insts, trs, defs, reg, _ = build()
        parent = insts.create_instance("Parent").instance
        trs.fire(parent.id, "pgo", actor="a", roles={"r"})
        assert store.get_instance(parent.id).state == "P2"

        live = LiveInstances(store, defs)
        assert live.live_instance_counts() == {}

    def test_udf_09_startup_passes_when_every_live_udf_is_registered(self):
        store, insts, trs, defs, reg, _ = build()
        insts.create_instance("Parent")
        live = LiveInstances(store, defs)
        report = verify_live_udfs(reg, live, also_check=live.also_check())
        assert report and report[0].registered is True

    def test_udf_09_startup_fails_when_a_live_udf_is_missing(self):
        store, insts, trs, defs, reg, _ = build()
        insts.create_instance("Parent")

        empty = UdfRegistry()                    # nothing registered
        live = LiveInstances(store, defs)
        with pytest.raises(MissingUdfError):
            verify_live_udfs(empty, live, also_check=live.also_check())

    def test_udf_09_also_check_covers_workflows_with_no_instances(self):
        store, insts, trs, defs, reg, _ = build()
        # no instances at all, but published definitions still reference UDFs
        live = LiveInstances(store, defs)
        assert live.live_instance_counts() == {}
        assert {d.name for d in live.also_check()} == {"Child", "Parent"}


# --------------------------------------------------------------------------
class TestApi02ModuleSurface:
    def test_the_spec_names_exist_on_the_engine(self):
        from workflow_engine.engine import Engine

        for name in (
            "save_draft", "publish", "retire",
            "create_instance", "get_instance", "get_history", "get_children",
            "available_actions", "fire",
            "run_scheduler_once", "run_scheduler_forever",
        ):
            assert hasattr(Engine, name), f"Engine is missing {name}"

    def test_tim_13_module_level_scheduler_functions_exist(self):
        from workflow_engine import engine

        assert callable(engine.run_scheduler_once)
        assert callable(engine.run_scheduler_forever)
        assert callable(engine.fire)
        assert callable(engine.create_instance)
        assert callable(engine.find_stuck)

    def test_the_engine_runs_a_workflow_end_to_end(self):
        from workflow_engine.engine import Engine

        reg = UdfRegistry()

        @reg.register("cgo")
        def cgo(ctx, engine):
            return "C2"

        @reg.register("pgo")
        def pgo(ctx, engine):
            return "P2"

        eng = Engine.build(registry=reg, loader=load_definition)
        # deploy() runs the publish gate, which requires Child too (VAL-14)
        eng.deploy(CHILD, PARENT)

        created = eng.create_instance("Parent", ctx={"x": 1})
        assert created.instance.state == "P1"
        assert [a.action for a in eng.available_actions(created.instance.id, {"r"})] == ["pgo"]

        result = eng.fire(created.instance.id, "pgo", actor="alice", roles={"r"})
        assert result.to_state == "P2"
        assert eng.get_instance(created.instance.id).state == "P2"
        assert len(eng.get_history(created.instance.id)) == 2

    def test_find_stuck_reports_idle_non_terminal_instances(self):
        from workflow_engine.engine import Engine

        reg = UdfRegistry()

        @reg.register("cgo")
        def cgo(ctx, engine):
            return "C2"

        @reg.register("pgo")
        def pgo(ctx, engine):
            return "P2"

        eng = Engine.build(registry=reg, loader=load_definition)
        eng.deploy(CHILD, PARENT)
        created = eng.create_instance("Parent")

        from workflow_engine.engine import find_stuck

        found = find_stuck(older_than=timedelta(seconds=0), engine=eng)
        assert [s.instance.id for s in found] == [created.instance.id]
        assert found[0].idle_for >= timedelta(0)


# --------------------------------------------------------------------------
class TestSettingsFromEnv:
    def test_settings_default_to_no_database(self, tmp_path, monkeypatch):
        settings = load_settings(dotenv=tmp_path / "absent.env", environ={})
        assert settings.has_database is False
        assert settings.db_config().driver == "sqlite"

    def test_a_dotenv_file_is_read(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text(
            "DATABASE_URL=postgresql://u:p@db:5433/engine\n"
            "WORKFLOW_WORKER_ID=w-7\n"
            "WORKFLOW_TIMER_MAX_ATTEMPTS=5\n",
            encoding="utf-8",
        )
        settings = load_settings(dotenv=env, environ={})
        assert settings.has_database is True
        cfg = settings.db_config()
        assert cfg.driver == "postgres" and cfg.host == "db" and cfg.port == 5433
        assert cfg.database == "engine" and cfg.user == "u"
        assert settings.worker_id == "w-7"
        assert settings.timer_max_attempts == 5

    def test_existing_environment_wins_over_the_file(self, tmp_path, monkeypatch):
        env = tmp_path / ".env"
        env.write_text("WORKFLOW_WORKER_ID=from-file\n", encoding="utf-8")
        assert load_settings(
            dotenv=env, environ={"WORKFLOW_WORKER_ID": "from-env"}
        ).worker_id == "from-env"


# --------------------------------------------------------------------------
class TestMigrations:
    """PER-06: Alembic owns the DDL, so there is no .sql file to drift."""

    def test_the_head_revision_is_on_disk(self):
        from workflow_engine.db.migrations import latest_revision, migrations_dir

        head = latest_revision()
        assert head is not None
        # the migration file named after the head revision must ship in the
        # PACKAGE, not merely exist in the repo (PER-06: package data)
        assert list((migrations_dir() / "versions").glob(f"{head}_*.py"))

    def test_no_sql_schema_files_remain(self):
        """The DDL lives in Alembic migrations, not in a hand-maintained .sql.

        `grants.sql` is not schema DDL — it is the PER-08 role template.
        """
        from pathlib import Path

        from workflow_engine.db.migrations import migrations_dir

        package_root = Path(str(migrations_dir())).parent
        stray = [
            p for p in package_root.glob("*.sql") if p.name != "grants.sql"
        ]
        assert stray == [], f"schema should live in migrations/, not {stray}"

    def test_migrate_and_downgrade_round_trip_on_sqlite(self, tmp_path):
        """PER-06: migrate to head, downgrade to base, migrate again.

        Done on a real SQLite FILE (not `:memory:`, which cannot survive the
        per-connection fallback and has no path for Alembic). This used to be
        skipped on the claim that PostgreSQL covered it; the PG suite only
        downgrades once and never re-upgrades, so the round trip was not checked
        anywhere. It is now checked here.
        """
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import current, downgrade, latest_revision, migrate

        url = f"sqlite:///{(tmp_path / 'roundtrip.db').as_posix()}"
        adapter = create_db_adapter(DBConfig.from_url(url))
        adapter.connect()
        try:
            migrate(adapter)
            assert current(adapter) == latest_revision()
            assert self._has_table(adapter, "workflow_instance")
            assert self._has_table(adapter, "state_timer")

            downgrade(adapter)                       # all the way to base
            assert not self._has_table(adapter, "workflow_instance")
            assert not self._has_table(adapter, "state_timer")

            migrate(adapter)                         # and forward again
            assert current(adapter) == latest_revision()
            assert self._has_table(adapter, "workflow_instance")
        finally:
            adapter.disconnect()

    @staticmethod
    def _has_table(adapter, name: str) -> bool:
        row = adapter.fetch_one(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = :n",
            {"n": name},
        )
        return row is not None
