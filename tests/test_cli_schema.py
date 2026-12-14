"""T-01 / T-02 / C-01..C-06: the CLI schema path, on a real PostgreSQL."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from workflow_engine.config import resolve_dsn

pytestmark = pytest.mark.postgres
ROOT = Path(__file__).resolve().parent.parent


def _dsn() -> str:
    dsn = resolve_dsn()
    if not dsn or not dsn.startswith(("postgresql://", "postgres://")):
        pytest.skip("needs a real PostgreSQL database")
    return dsn


def _run(*args: str, timeout: int = 180):
    return subprocess.run(
        [sys.executable, "-m", "workflow_engine", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={**os.environ},
        timeout=timeout,
    )


def _admin():
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig

    adapter = create_db_adapter(DBConfig.from_url(_dsn()))
    adapter.connect()
    return adapter


@pytest.fixture
def schema():
    name = f"wf_cli_{uuid.uuid4().hex[:8]}"
    yield name
    adapter = _admin()
    try:
        adapter.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
    finally:
        adapter.disconnect()


class TestSchemaPath:
    def test_migrate_check_and_engine_startup(self, schema):
        from workflow_engine import Config, Engine
        from workflow_engine.testing import fixed_registry

        dsn = _dsn()
        migrated = _run("migrate", "--dsn", dsn, "--schema", schema)
        assert migrated.returncode == 0, migrated.stderr
        assert schema in migrated.stdout

        checked = _run("check", "--dsn", dsn, "--schema", schema)
        assert checked.returncode == 0, checked.stdout + checked.stderr
        assert "schema version   ok" in checked.stdout

        engine = Engine(Config(
            dsn=dsn, schema=schema, registry=fixed_registry(go="Done")
        ))
        engine.close()

    def test_an_unmigrated_schema_fails_the_startup_check(self, schema):
        from workflow_engine import Config, Engine, SchemaVersionError
        from workflow_engine.testing import fixed_registry

        admin = _admin()
        try:
            admin.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        finally:
            admin.disconnect()
        with pytest.raises(SchemaVersionError) as caught:
            Engine(Config(
                dsn=_dsn(), schema=schema, registry=fixed_registry(go="Done")
            ))
        assert caught.value.status == "missing"
        assert "no workflow schema" in str(caught.value)

    def test_reset_leaves_public_alone(self, schema):
        dsn = _dsn()
        assert _run("migrate", "--dsn", dsn, "--schema", schema).returncode == 0

        admin = _admin()
        try:
            admin.execute(
                "CREATE TABLE IF NOT EXISTS public.wf_public_marker (id integer)"
            )
            result = _run("reset", "--dsn", dsn, "--schema", schema)
            assert result.returncode == 0, result.stderr
            still = admin.fetch_one(
                "SELECT to_regclass('public.wf_public_marker') AS t"
            )
            assert still and still["t"] is not None
        finally:
            admin.execute("DROP TABLE IF EXISTS public.wf_public_marker")
            admin.disconnect()

    def test_two_schemas_do_not_see_each_other(self, schema):
        from workflow_engine import Config, Engine
        from workflow_engine.testing import fixed_registry, make_definition

        other = f"wf_other_{uuid.uuid4().hex[:8]}"
        dsn = _dsn()
        assert _run("migrate", "--dsn", dsn, "--schema", schema).returncode == 0
        assert _run("migrate", "--dsn", dsn, "--schema", other).returncode == 0
        try:
            first = Engine(Config(
                dsn=dsn, schema=schema, registry=fixed_registry(go="Done")
            ))
            try:
                first.deploy(make_definition("Isolated"))
                first.create_instance("Isolated")
            finally:
                first.close()

            second = Engine(Config(
                dsn=dsn, schema=other, registry=fixed_registry(go="Done")
            ))
            try:
                assert second.list_instances().total == 0
            finally:
                second.close()
        finally:
            admin = _admin()
            try:
                admin.execute(f'DROP SCHEMA IF EXISTS "{other}" CASCADE')
            finally:
                admin.disconnect()

    def test_two_concurrent_migrates_are_safe(self, schema):
        dsn = _dsn()
        processes = [
            subprocess.Popen(
                [sys.executable, "-m", "workflow_engine", "migrate",
                 "--dsn", dsn, "--schema", schema],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env={**os.environ},
            )
            for _ in range(2)
        ]
        outputs = [p.communicate(timeout=180) for p in processes]
        assert all(p.returncode == 0 for p in processes), outputs


class TestSchemaValidation:
    def test_invalid_schema_is_rejected_before_sql(self):
        result = _run("migrate", "--dsn", _dsn(), "--schema", 'bad; DROP TABLE x')
        assert result.returncode == 2
        assert "invalid schema" in result.stderr.lower()

    def test_invalid_app_role_is_rejected_before_sql(self):
        result = _run(
            "migrate", "--dsn", _dsn(), "--app-role", 'x"; DROP TABLE y;--'
        )
        assert result.returncode == 2
        assert "invalid application role" in result.stderr.lower()


class TestGrants:
    def test_grants_use_the_named_schema_and_keep_history_append_only(self, schema):
        role = f"wf_app_{uuid.uuid4().hex[:8]}"
        admin = _admin()
        try:
            try:
                admin.execute(f'CREATE ROLE "{role}"')
            except Exception as exc:  # noqa: BLE001 - a test environment may forbid it
                pytest.skip(f"cannot create roles here: {exc}")
            try:
                result = _run(
                    "migrate", "--dsn", _dsn(), "--schema", schema,
                    "--app-role", role,
                )
                assert result.returncode == 0, result.stdout + result.stderr

                rows = admin.fetch_all(
                    "SELECT privilege_type FROM information_schema.role_table_grants "
                    "WHERE grantee = :role AND table_schema = :schema "
                    "AND table_name = 'instance_history'",
                    {"role": role, "schema": schema},
                )
                privileges = {str(r["privilege_type"]).upper() for r in rows}
                assert {"SELECT", "INSERT"} <= privileges
                assert "UPDATE" not in privileges
                assert "DELETE" not in privileges
            finally:
                try:
                    admin.execute(f'DROP OWNED BY "{role}"')
                    admin.execute(f'DROP ROLE "{role}"')
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    pass
        finally:
            admin.disconnect()
