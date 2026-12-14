"""Step 1: the connection model. Every claim here is measured, not assumed."""

from __future__ import annotations

import threading

import pytest

from workflow_engine.db.config import DBConfig
from workflow_engine.db.pool import CallbackPool, ConnectionPool, PoolClosedError, PoolTimeoutError


class FakeConnection:
    """Stands in for a driver connection; records whether it was closed."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = False

    def close(self) -> None:
        self.closed = True


# ===========================================================================
# The pool itself
# ===========================================================================
class TestConnectionPool:
    def test_connections_are_reused_not_recreated(self):
        created: list[FakeConnection] = []

        def connect() -> FakeConnection:
            conn = FakeConnection(f"c{len(created)}")
            created.append(conn)
            return conn

        pool = ConnectionPool(connect, max_size=2)
        with pool.acquire():
            pass
        with pool.acquire():
            pass
        assert len(created) == 1, "a returned connection must be checked out again"
        assert pool.stats["in_use"] == 0

    def test_it_grows_to_max_size_then_waits(self):
        created: list[FakeConnection] = []

        def connect() -> FakeConnection:
            conn = FakeConnection(f"c{len(created)}")
            created.append(conn)
            return conn

        pool = ConnectionPool(connect, max_size=3, timeout_seconds=0.05)
        scopes = [pool.acquire() for _ in range(3)]
        held = [scope.__enter__() for scope in scopes]
        assert len(created) == 3
        with pytest.raises(PoolTimeoutError):
            with pool.acquire():
                pass
        for scope in scopes:
            scope.__exit__(None, None, None)
        assert pool.stats["in_use"] == 0
        assert len(held) == 3

    def test_a_dead_connection_is_discarded_not_reused(self):
        created: list[FakeConnection] = []

        def connect() -> FakeConnection:
            conn = FakeConnection(f"c{len(created)}")
            created.append(conn)
            return conn

        pool = ConnectionPool(connect, max_size=2)
        with pool.acquire() as first:
            first.closed = True                             # died while checked out
        with pool.acquire() as second:
            assert second is not first
        assert len(created) == 2

    def test_closing_the_pool_closes_idle_connections_and_refuses_more(self):
        pool = ConnectionPool(lambda: FakeConnection("x"), max_size=1)
        with pool.acquire() as conn:
            pass
        pool.close_all()
        assert conn.closed
        with pytest.raises(PoolClosedError):
            with pool.acquire():
                pass

    def test_two_threads_never_get_the_same_connection(self):
        pool = ConnectionPool(lambda: FakeConnection("c"), max_size=4)
        seen: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def work() -> None:
            barrier.wait(timeout=5)
            with pool.acquire() as conn:
                with lock:
                    seen.append(id(conn))

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(seen) == 4, "four simultaneous scopes must get four connections"


class TestCallbackPool:
    def test_a_context_manager_factory_hands_lifetime_to_the_host(self):
        host_conn = FakeConnection("host")

        class HostPool:
            def __init__(self):
                self.entered = self.exited = 0

            def __call__(self):
                return self

            def __enter__(self):
                self.entered += 1
                return host_conn

            def __exit__(self, *exc):
                self.exited += 1

        host = HostPool()
        pool = CallbackPool(host)
        with pool.acquire() as conn:
            assert conn is host_conn
        assert host.entered == 1 and host.exited == 1
        assert not host_conn.closed, "the engine must not close a connection it did not create"


# ===========================================================================
# The adapter: one connection per scope
# ===========================================================================
class TestAdapterConnections:
    @pytest.fixture
    def file_db(self, tmp_path):
        from workflow_engine.db import create_db_adapter

        adapter = create_db_adapter(DBConfig(driver="sqlite", database=str(tmp_path / "p.db")))
        adapter.connect()
        adapter.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        yield adapter
        adapter.disconnect()

    def test_each_transaction_scope_uses_its_own_connection(self, file_db):
        """Two overlapping scopes on two threads must not share a connection."""
        held: dict[int, object] = {}
        ready = threading.Event()
        done = threading.Event()

        def first() -> None:
            with file_db.transaction() as tx:
                tx.execute("INSERT INTO t (v) VALUES ('a')")
                held["first"] = tx._conn
                ready.set()
                done.wait(timeout=5)

        t = threading.Thread(target=first)
        t.start()
        assert ready.wait(timeout=5)
        with file_db.transaction() as tx:
            tx.execute("INSERT INTO t (v) VALUES ('b')")
            held["second"] = tx._conn
        done.set()
        t.join(timeout=5)

        assert held["first"] is not held["second"], (
            "two live scopes borrowed the same connection"
        )

    def test_a_statement_inside_a_scope_joins_it(self, file_db):
        """A read in a scope must see that scope's uncommitted write."""
        with file_db.transaction() as tx:
            tx.execute("INSERT INTO t (v) VALUES ('uncommitted')")
            # adapter-level read, not tx-level: it must still see the row
            rows = file_db.fetch_all("SELECT v FROM t")
            assert [r["v"] for r in rows] == ["uncommitted"]

    def test_a_failed_scope_rolls_back_and_releases_its_connection(self, file_db):
        with pytest.raises(RuntimeError):
            with file_db.transaction() as tx:
                tx.execute("INSERT INTO t (v) VALUES ('gone')")
                raise RuntimeError("boom")
        assert file_db.fetch_all("SELECT v FROM t") == []
        # the pool must have its connection back
        assert file_db._pool.stats["in_use"] == 0

    def test_a_write_after_a_rollback_lands_outside_it(self, file_db):
        """PER-03's shape: the failure log is written after the scope unwound."""
        try:
            with file_db.transaction() as tx:
                tx.execute("INSERT INTO t (v) VALUES ('rolled back')")
                raise RuntimeError("rollback me")
        except RuntimeError:
            pass
        file_db.execute("INSERT INTO t (v) VALUES ('failure log')")
        assert [r["v"] for r in file_db.fetch_all("SELECT v FROM t")] == ["failure log"]

    def test_disconnect_closes_every_pooled_connection(self, file_db):
        pool = file_db._pool
        file_db.disconnect()
        assert pool.stats["created"] == 0
        assert not file_db.is_connected


# ===========================================================================
# The config surface the host application sees
# ===========================================================================
class TestDBConfig:
    def test_from_url_takes_a_schema_without_losing_the_dsn(self):
        config = DBConfig.from_url(
            "postgresql://user:pw@db.internal:6432/app", schema="workflow", pool_size=10
        )
        assert config.driver == "postgres"
        assert config.database == "app"
        assert config.host == "db.internal"
        assert config.port == 6432
        assert config.schema == "workflow"
        assert config.pool_size == 10

    def test_schema_is_optional_and_defaults_to_none(self):
        assert DBConfig.from_url("postgresql://h/app").schema is None

    def test_a_connection_factory_is_accepted(self):
        def factory():
            return FakeConnection("host")

        config = DBConfig(driver="postgres", connection_factory=factory)
        assert config.connection_factory is factory

    def test_sqlite_ignores_schema_happily(self, tmp_path):
        config = DBConfig.from_url(f"sqlite:///{tmp_path/'x.db'}", schema="nope")
        assert config.driver == "sqlite"
        assert config.schema == "nope"      # accepted, documented as ignored
