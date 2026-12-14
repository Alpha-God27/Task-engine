"""T-07 / OPS-02: the metrics API, on memory and on a real SQL file."""

from __future__ import annotations

import pytest

from workflow_engine import Config, Engine, UdfRegistry
from workflow_engine.testing import FakeClock, fixed_registry, make_definition


def _timer_definition(name: str = "Timed", udf: str = "timeout") -> dict:
    return {
        "name": name,
        "version": 1,
        "states": [
            {"name": "Waiting", "is_start_state": True},
            {"name": "Expired", "is_end_state": True, "outcome": "expired"},
        ],
        "transitions": [
            {
                "from": ["Waiting"], "targets": ["Expired"], "udf": udf,
                "trigger": "timer", "after": "PT1H",
            }
        ],
    }


class TestMemoryMetrics:
    def test_counts_and_time_in_state(self):
        clock = FakeClock()
        reg = fixed_registry(go="Done")
        engine = Engine.build(registry=reg, clock=clock)
        try:
            engine.deploy(make_definition("Metric"))
            a = engine.create_instance("Metric").instance
            engine.create_instance("Metric")
            engine.create_instance("Metric")
            engine.fire(a.id, "go", actor="a", roles={"user"})

            clock.advance(hours=2)
            metrics = engine.metrics()

            counts = metrics["instances_by_workflow_and_state"]["Metric"]
            assert counts == {"Start": 2, "Done": 1}
            # terminal instances do not contribute to time-in-state
            assert "Done" not in metrics["time_in_state"]["Metric"]
            oldest = metrics["time_in_state"]["Metric"]["Start"]["oldest_seconds"]
            assert oldest >= 2 * 3600 - 1
            assert metrics["generated_at"] == clock.now.isoformat()
        finally:
            engine.close()

    def test_empty_database_returns_zeros_not_errors(self):
        engine = Engine.build(registry=UdfRegistry())
        try:
            metrics = engine.metrics()
            assert metrics["instances_by_workflow_and_state"] == {}
            assert metrics["time_in_state"] == {}
            assert metrics["timers"] == {"pending": {}, "overdue": {}, "failed": {}}
            assert metrics["failed_attempts"] == {}
        finally:
            engine.close()

    def test_timers_pending_and_overdue(self):
        clock = FakeClock()
        engine = Engine.build(registry=fixed_registry(timeout="Expired"), clock=clock)
        try:
            engine.deploy(_timer_definition())
            engine.create_instance("Timed")
            assert engine.metrics()["timers"]["pending"] == {"Timed": 1}
            assert engine.metrics()["timers"]["overdue"] == {}

            clock.advance(hours=2)
            assert engine.metrics()["timers"]["overdue"] == {"Timed": 1}
        finally:
            engine.close()

    def test_failed_timer_is_reported(self):
        clock = FakeClock()
        reg = UdfRegistry()

        @reg.register("timeout")
        def timeout(ctx, engine):
            raise ValueError("boom")

        engine = Engine.build(
            registry=reg, clock=clock, timer_max_attempts=1
        )
        try:
            engine.deploy(_timer_definition())
            engine.create_instance("Timed")
            clock.advance(hours=2)
            engine.run_scheduler_once()
            metrics = engine.metrics()
            assert metrics["timers"]["failed"] == {"Timed": 1}
        finally:
            engine.close()

    def test_failed_attempt_counts_by_udf(self):
        reg = UdfRegistry()

        @reg.register("boom")
        def boom(ctx, engine):
            raise ValueError("no")

        engine = Engine.build(registry=reg)
        try:
            engine.deploy(
                make_definition(
                    "Failures",
                    transitions=[{
                        "from": ["Start"], "targets": ["Done"], "udf": "boom",
                        "trigger": "manual", "action": "go", "allowedRoles": ["user"],
                    }],
                )
            )
            inst = engine.create_instance("Failures").instance
            with pytest.raises(Exception):
                engine.fire(inst.id, "go", actor="a", roles={"user"})
            assert engine.metrics()["failed_attempts"]["Failures"]["boom"] == 1
        finally:
            engine.close()

    def test_prometheus_text_has_no_instance_labels(self):
        engine = Engine.build(registry=fixed_registry(go="Done"))
        try:
            engine.deploy(make_definition("Prom"))
            inst = engine.create_instance("Prom").instance
            text = engine.metrics_prometheus()
            assert "workflow_instances{" in text
            assert 'workflow="Prom"' in text
            assert inst.id not in text
            assert "workflow_timers" in text
        finally:
            engine.close()


class TestSqlMetrics:
    def test_the_same_metrics_on_a_sqlite_file(self, tmp_path):
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate

        url = f"sqlite:///{(tmp_path / 'metrics.db').as_posix()}"
        adapter = create_db_adapter(DBConfig.from_url(url))
        adapter.connect()
        try:
            migrate(adapter)
        finally:
            adapter.disconnect()

        clock = FakeClock()
        engine = Engine(Config(
            dsn=url, registry=fixed_registry(go="Done"), clock=clock,
        ))
        try:
            engine.deploy(make_definition("SqlMetric"))
            inst = engine.create_instance("SqlMetric").instance
            engine.fire(inst.id, "go", actor="a", roles={"user"})
            clock.advance(minutes=90)
            metrics = engine.metrics()
            assert metrics["instances_by_workflow_and_state"]["SqlMetric"] == {"Done": 1}
            assert "Done" not in metrics["time_in_state"].get("SqlMetric", {})
        finally:
            engine.close()
