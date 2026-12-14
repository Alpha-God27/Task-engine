"""T-03, T-04, T-11, T-13, T-15, T-16: release fixes and their regressions."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from workflow_engine.db.config import DBConfig, is_identifier
from workflow_engine.db.errors import ConfigError, SchemaVersionError
from workflow_engine.db.settings import Settings, load_settings


class TestSqliteUrls:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("sqlite://", ":memory:"),
            ("sqlite:///:memory:", ":memory:"),
            ("sqlite:///relative.db", "relative.db"),
            ("sqlite:////absolute/path.db", "/absolute/path.db"),
            ("sqlite:///C:/windows/x.db", "C:/windows/x.db"),
            ("sqlite:///my file.db", "my file.db"),
            ("sqlite:///~/x.db", os.path.expanduser("~/x.db")),
        ],
    )
    def test_paths_resolve_where_expected(self, url, expected):
        assert DBConfig.from_url(url).database == expected

    def test_query_parameters_are_kept_as_options(self):
        config = DBConfig.from_url("sqlite:///x.db?timeout=5")
        assert config.database == "x.db"
        assert config.options == {"timeout": "5"}

    def test_a_uri_database_keeps_its_query(self):
        config = DBConfig.from_url(
            "sqlite:///file:memdb1?mode=memory&cache=shared"
        )
        assert config.database.startswith("file:memdb1")
        assert "mode=memory" in config.database


class TestIdentifiers:
    @pytest.mark.parametrize(
        "value,ok",
        [
            ("workflow", True),
            ("wf_1", True),
            ("WorkFlow", True),
            ("1wf", False),
            ("", False),
            ("has space", False),
            ('quote"', False),
            ("semi;colon", False),
            ("ümlaut", False),
            ("x" * 64, False),
        ],
    )
    def test_identifier_rule(self, value, ok):
        assert is_identifier(value) is ok

    def test_config_rejects_an_injection_attempt(self):
        with pytest.raises(ValueError):
            from workflow_engine import Config

            Config(schema='workflow"; DROP TABLE x;--')


class TestSchemaVersionStatuses:
    @pytest.mark.parametrize(
        "applied,expected,status",
        [
            ("0007", "0008", "older"),
            ("0009", "0008", "newer"),
            ("abc", "0008", "indeterminate"),
            ("0008", "deadbeef", "indeterminate"),
        ],
    )
    def test_status_is_distinct(self, monkeypatch, applied, expected, status):
        from workflow_engine.db import migrations

        monkeypatch.setattr(migrations, "current", lambda adapter: applied)
        monkeypatch.setattr(migrations, "expected_revision", lambda: expected)
        with pytest.raises(SchemaVersionError) as caught:
            migrations.check_schema_version(object())
        assert caught.value.status == status

    def test_equal_revisions_pass(self, monkeypatch):
        from workflow_engine.db import migrations

        monkeypatch.setattr(migrations, "current", lambda adapter: "0008")
        monkeypatch.setattr(migrations, "expected_revision", lambda: "0008")
        assert migrations.check_schema_version(object()) == "0008"

    def test_missing_schema_is_missing(self, monkeypatch):
        from workflow_engine.db import migrations

        monkeypatch.setattr(migrations, "current", lambda adapter: None)
        monkeypatch.setattr(migrations, "expected_revision", lambda: "0008")
        with pytest.raises(SchemaVersionError) as caught:
            migrations.check_schema_version(object())
        assert caught.value.status == "missing"


class TestDriverSettingRemoved:
    def test_settings_has_no_driver_field(self):
        assert "driver" not in Settings.__dataclass_fields__

    def test_workflow_db_driver_is_not_read(self):
        settings = load_settings(
            environ={"WORKFLOW_DB_DRIVER": "sqlite"}, dotenv=Path("does-not-exist")
        )
        assert not hasattr(settings, "driver")


class TestFromSettingsInMemory:
    def test_migrate_schema_with_memory_sqlite_is_refused(self, monkeypatch):
        from workflow_engine import Engine

        monkeypatch.setattr(
            "workflow_engine.db.settings.load_settings",
            lambda: Settings(
                database_url="sqlite:///:memory:",
                worker_id="test",
                timer_stale_seconds=300,
                timer_max_attempts=3,
            ),
        )
        with pytest.raises(ConfigError, match="in-memory SQLite"):
            Engine.from_settings(migrate_schema=True)


class TestEnvExampleTracked:
    def test_gitignore_negates_the_example(self):
        root = Path(__file__).resolve().parent.parent
        lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
        assert ".env*" in lines
        assert "!.env.example" in lines
        assert (root / ".env.example").exists()


class TestNestedContext:
    def test_a_nested_ctx_reaches_the_udf_and_is_stored(self):
        from workflow_engine import Engine, UdfRegistry
        from workflow_engine.testing import make_definition

        reg = UdfRegistry()

        @reg.register("go")
        def go(ctx, engine):
            assert ctx["nested"]["x"] == 1
            ctx["nested"]["y"] = 2
            return "Done"

        engine = Engine.build(registry=reg)
        try:
            engine.deploy(make_definition("Nested"))
            inst = engine.create_instance(
                "Nested", ctx={"nested": {"x": 1}}
            ).instance
            engine.fire(inst.id, "go", actor="a", roles={"user"})
            assert engine.get_instance(inst.id).ctx["nested"]["y"] == 2
        finally:
            engine.close()


class TestMigrateDoesNotDisableLogging:
    def test_alembic_keeps_existing_loggers_enabled(self, tmp_path):
        import logging

        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate

        logger = logging.getLogger("workflow_engine.fire")
        assert not logger.disabled
        url = f"sqlite:///{(tmp_path / 'logging.db').as_posix()}"
        adapter = create_db_adapter(DBConfig.from_url(url))
        adapter.connect()
        try:
            migrate(adapter)
        finally:
            adapter.disconnect()
        assert not logger.disabled


class TestDeprecatedAliases:
    def test_old_store_names_alias_the_sql_names_with_a_warning(self):
        import workflow_engine.instances.postgres as instances_pg
        import workflow_engine.instances.postgres_timers as timers_pg
        import workflow_engine.versioning.postgres as versioning_pg

        with pytest.warns(DeprecationWarning):
            assert instances_pg.PostgresInstanceStore is instances_pg.SqlInstanceStore
        with pytest.warns(DeprecationWarning):
            assert timers_pg.PostgresTimerStore is timers_pg.SqlTimerStore
        with pytest.warns(DeprecationWarning):
            assert versioning_pg.PostgresDefinitionStore is versioning_pg.SqlDefinitionStore
