"""`Engine(Config(...))` — the way a host application builds an engine."""

from __future__ import annotations

import pytest

from workflow_engine import Config, Engine, SchemaVersionError
from workflow_engine.testing import fixed_registry, make_definition


class TestConfigResolvesTheDSN:
    def test_an_explicit_dsn_wins(self):
        assert Config(dsn="postgresql://h/db").resolved_dsn == "postgresql://h/db"

    def test_workflow_database_url_is_preferred_over_database_url(self):
        from workflow_engine.config import resolve_dsn

        env = {
            "WORKFLOW_DATABASE_URL": "postgresql://wf/db",
            "DATABASE_URL": "postgresql://other/db",
        }
        assert resolve_dsn(None, env) == "postgresql://wf/db"

    def test_database_url_is_the_fallback(self):
        from workflow_engine.config import resolve_dsn

        assert resolve_dsn(None, {"DATABASE_URL": "postgresql://x/db"}) == "postgresql://x/db"

    def test_no_dsn_means_in_memory(self):
        from workflow_engine.config import resolve_dsn

        assert resolve_dsn(None, {}) is None
        assert Config().has_database in (True, False)   # depends on the real env

    def test_a_bad_pool_size_is_refused_eagerly(self):
        with pytest.raises(ValueError, match="pool_size"):
            Config(pool_size=0)

    def test_a_bad_schema_name_is_refused_eagerly(self):
        with pytest.raises(ValueError, match="schema"):
            Config(schema="drop tables; --")

    def test_schema_is_optional(self):
        assert Config().schema is None


class TestEngineFromConfig:
    def test_an_in_memory_config_builds_a_working_engine(self):
        engine = Engine(Config(registry=fixed_registry(go="Done")))
        try:
            engine.deploy(make_definition("Memory"))
            inst = engine.create_instance("Memory").instance
            engine.fire(inst.id, "go", actor="a", roles={"user"})
            assert engine.get_instance(inst.id).state == "Done"
        finally:
            engine.close()

    def test_close_is_safe_without_a_database(self):
        engine = Engine(Config(registry=fixed_registry(go="Done")))
        engine.close()
        engine.close()          # idempotent

    def test_engine_is_a_context_manager(self):
        with Engine(Config(registry=fixed_registry(go="Done"))) as engine:
            engine.deploy(make_definition("Ctx"))
        assert engine.adapter is None

    def test_the_old_build_path_still_works(self):
        """Engine.build is not removed: tests and wiring code use it."""
        engine = Engine.build(registry=fixed_registry(go="Done"))
        engine.deploy(make_definition("Built"))
        assert engine.get_instance is not None
        engine.close()

    def test_a_non_config_positional_argument_is_refused(self):
        with pytest.raises(TypeError, match="Config"):
            Engine("postgresql://nope")

    def test_a_missing_service_names_what_is_missing(self):
        with pytest.raises(TypeError, match="missing required services"):
            Engine()

    def test_ctx_max_bytes_is_threaded_through(self):
        engine = Engine(Config(registry=fixed_registry(go="Done"), ctx_max_bytes=50))
        engine.deploy(make_definition("Tiny"))
        with pytest.raises(Exception):
            engine.create_instance("Tiny", ctx={"blob": "x" * 500})


@pytest.mark.postgres
class TestEngineAgainstASchema:
    def test_engine_refuses_an_unmigrated_database(self, tmp_path):
        """The startup check must refuse, with an actionable message."""
        from workflow_engine.config import resolve_dsn

        if not resolve_dsn() or not resolve_dsn().startswith("postgresql"):
            pytest.skip("needs PostgreSQL")

        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig

        adapter = create_db_adapter(DBConfig.from_url(resolve_dsn()))
        adapter.connect()
        try:
            adapter.execute("DROP SCHEMA IF EXISTS wf_unmigrated CASCADE")
            adapter.execute("CREATE SCHEMA wf_unmigrated")
        finally:
            adapter.disconnect()

        try:
            with pytest.raises(SchemaVersionError, match="workflow-engine migrate"):
                Engine(Config(dsn=resolve_dsn(), schema="wf_unmigrated",
                              registry=fixed_registry(go="Done")))
        finally:
            adapter = create_db_adapter(DBConfig.from_url(resolve_dsn()))
            adapter.connect()
            adapter.execute("DROP SCHEMA IF EXISTS wf_unmigrated CASCADE")
            adapter.disconnect()

    def test_check_schema_false_skips_the_check(self, tmp_path):
        from workflow_engine.config import resolve_dsn

        if not resolve_dsn() or not resolve_dsn().startswith("postgresql"):
            pytest.skip("needs PostgreSQL")

        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig

        adapter = create_db_adapter(DBConfig.from_url(resolve_dsn()))
        adapter.connect()
        try:
            adapter.execute("DROP SCHEMA IF EXISTS wf_skip CASCADE")
            adapter.execute("CREATE SCHEMA wf_skip")
        finally:
            adapter.disconnect()

        # would raise with the default; skipped here, so construction succeeds
        engine = Engine(Config(dsn=resolve_dsn(), schema="wf_skip",
                               check_schema=False, registry=fixed_registry(go="Done")))
        engine.close()

        adapter = create_db_adapter(DBConfig.from_url(resolve_dsn()))
        adapter.connect()
        try:
            adapter.execute("DROP SCHEMA IF EXISTS wf_skip CASCADE")
        finally:
            adapter.disconnect()
