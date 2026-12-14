"""`schema=` keeps this library out of the host's way, on a real server.

Every table name is unqualified, so isolation comes from `search_path` on both
the runtime connection and the Alembic DDL connection. These tests prove the
tables land in the named schema, that a host table in `public` is untouched, and
that two schemas in one database do not see each other.

IMPORTANT: these tests need to prove that NOTHING lands in `public`. That means
they must observe a clean `public`, and the other PostgreSQL suite
(`test_postgres_integration.py`) migrates its tables into `public` and resets
between tests. Sharing one database makes the two suites race: whichever fixture
runs mid-test can drop `state_timer` from under the other.

So this module creates its OWN database (`wf_isolation_tests`) and drops it at the
end. Slower, but the assertion "public is empty" is only meaningful in a database
this module controls.
"""

from __future__ import annotations

import uuid

import pytest

from workflow_engine.config import resolve_dsn

pytestmark = pytest.mark.postgres


def _admin_dsn() -> str:
    dsn = resolve_dsn()
    if not dsn or not dsn.startswith("postgresql"):
        pytest.skip("needs a real PostgreSQL database")
    return dsn


@pytest.fixture(scope="module")
def isolated_db():
    """A database of this module's own, so `public` is ours to assert about."""
    from urllib.parse import urlparse

    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig

    admin = create_db_adapter(DBConfig.from_url(_admin_dsn()))
    admin.connect()
    name = f"wf_iso_{uuid.uuid4().hex[:8]}"
    admin.execute(f'CREATE DATABASE "{name}"')
    admin.disconnect()

    parsed = urlparse(_admin_dsn())
    credentials = ""
    if parsed.username:
        credentials = f"{parsed.username}:{parsed.password}@"
    scoped = (
        f"postgresql://{credentials}{parsed.hostname}:{parsed.port or 5432}/{name}"
    )
    try:
        yield scoped
    finally:
        cleanup = create_db_adapter(DBConfig.from_url(_admin_dsn()))
        cleanup.connect()
        try:
            # terminate stragglers so DROP DATABASE is not blocked
            cleanup.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :n AND pid <> pg_backend_pid()",
                {"n": name},
            )
            cleanup.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            cleanup.disconnect()


#: Set by the `clean_schemas` fixture; the isolated database's DSN.
_ISOLATED_DSN: str | None = None


def _dsn(isolated_db: str | None = None) -> str:
    """The DSN for this module's own database."""
    if isolated_db is not None:
        return isolated_db
    assert _ISOLATED_DSN, "clean_schemas must run first"
    return _ISOLATED_DSN


@pytest.fixture
def clean_schemas(isolated_db):
    """The module's own database, with the two test schemas and a host table.

    Nothing here touches another suite's tables, because there is no other suite
    in this database.
    """
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig

    names = ("wf_iso_a", "wf_iso_b")
    adapter = create_db_adapter(DBConfig.from_url(isolated_db))
    adapter.connect()
    try:
        global _ISOLATED_DSN
        _ISOLATED_DSN = isolated_db
        for name in names:
            adapter.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")
            adapter.execute(f"CREATE SCHEMA {name}")
        adapter.execute("DROP TABLE IF EXISTS public.host_ping")
        adapter.execute("CREATE TABLE public.host_ping (id int)")
        yield names
        for name in names:
            adapter.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")
        adapter.execute("DROP TABLE IF EXISTS public.host_ping")
    finally:
        adapter.disconnect()


def _where(adapter, table: str) -> list[str]:
    rows = adapter.fetch_all(
        "SELECT table_schema FROM information_schema.tables "
        "WHERE table_name = :t AND table_schema IN "
        "('public','wf_iso_a','wf_iso_b') ORDER BY table_schema",
        {"t": table},
    )
    return [r["table_schema"] for r in rows]


class TestSchemaIsolation:
    def test_migrate_puts_every_table_in_the_named_schema(self, clean_schemas):
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate

        adapter = create_db_adapter(DBConfig.from_url(_dsn(), schema="wf_iso_a"))
        adapter.connect()
        try:
            migrate(adapter)
            for table in (
                "workflow_definition", "workflow_instance", "instance_history",
                "state_timer", "failed_attempt", "effect_outbox",
                "workflow_definition_revision", "alembic_version",
            ):
                assert _where(adapter, table) == ["wf_iso_a"], (
                    f"{table} is not in wf_iso_a: {_where(adapter, table)}"
                )
        finally:
            adapter.disconnect()

    def test_the_host_tables_in_public_are_untouched(self, clean_schemas):
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate

        adapter = create_db_adapter(DBConfig.from_url(_dsn(), schema="wf_iso_a"))
        adapter.connect()
        try:
            migrate(adapter)
            assert _where(adapter, "host_ping") == ["public"]
            # and this library created nothing in public
            assert _where(adapter, "workflow_instance") == ["wf_iso_a"]
        finally:
            adapter.disconnect()

    def test_an_engine_runs_inside_the_schema(self, clean_schemas):
        from workflow_engine import Config, Engine
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate
        from workflow_engine.testing import fixed_registry, make_definition

        adapter = create_db_adapter(DBConfig.from_url(_dsn(), schema="wf_iso_a"))
        adapter.connect()
        migrate(adapter)
        adapter.disconnect()

        engine = Engine(Config(dsn=_dsn(), schema="wf_iso_a",
                               registry=fixed_registry(go="Done")))
        try:
            engine.deploy(make_definition("Isolated"))
            inst = engine.create_instance("Isolated").instance
            engine.fire(inst.id, "go", actor="a", roles={"user"})
            assert engine.get_instance(inst.id).state == "Done"
            assert len(engine.get_history(inst.id)) == 2
        finally:
            engine.close()

    def test_two_schemas_do_not_see_each_other(self, clean_schemas):
        """The point of the whole thing: two deployments, one database."""
        from workflow_engine import Config, Engine
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate
        from workflow_engine.testing import fixed_registry, make_definition

        for name in clean_schemas:
            adapter = create_db_adapter(DBConfig.from_url(_dsn(), schema=name))
            adapter.connect()
            migrate(adapter)
            adapter.disconnect()

        engine_a = Engine(Config(dsn=_dsn(), schema="wf_iso_a",
                                 registry=fixed_registry(go="Done")))
        engine_b = Engine(Config(dsn=_dsn(), schema="wf_iso_b",
                                 registry=fixed_registry(go="Done")))
        try:
            engine_a.deploy(make_definition("OnlyInA"))
            assert engine_a.latest_published("OnlyInA") is not None
            # schema B has never heard of it
            assert engine_b.latest_published("OnlyInA") is None
        finally:
            engine_a.close()
            engine_b.close()

    def test_the_version_check_reads_the_right_schema(self, clean_schemas):
        """`current()` must read alembic_version from the schema, not public."""
        from workflow_engine import SCHEMA_VERSION
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import check_schema_version, current, migrate

        adapter = create_db_adapter(DBConfig.from_url(_dsn(), schema="wf_iso_b"))
        adapter.connect()
        try:
            assert current(adapter) is None
            migrate(adapter)
            assert current(adapter) == SCHEMA_VERSION
            assert check_schema_version(adapter) == SCHEMA_VERSION
        finally:
            adapter.disconnect()
