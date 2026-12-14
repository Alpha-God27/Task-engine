"""Tests for database connection adapters and worker adapter pattern."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from workflow_engine.db import (
    ConstraintViolationError,
    DBConfig,
    DriverNotInstalledError,
    PostgresDatabaseAdapter,
    SqliteDatabaseAdapter,
    WorkerDatabasePort,
    WorkerDBAdapter,
    create_db_adapter,
    create_worker_adapter,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def sqlite_adapter() -> SqliteDatabaseAdapter:
    adapter = SqliteDatabaseAdapter(DBConfig(driver="sqlite", database=":memory:"))
    adapter.connect()
    # Create reference schema needed for workflow & worker operations
    adapter.execute("""
        CREATE TABLE state_timer (
            id TEXT PRIMARY KEY,
            instance_id TEXT NOT NULL,
            workflow TEXT NOT NULL,
            workflow_version INTEGER NOT NULL,
            from_state TEXT NOT NULL,
            state_entry TEXT NOT NULL,
            due_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            claimed_by TEXT,
            claimed_at TEXT,
            completed_at TEXT,
            failed_at TEXT,
            last_error TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            updated_at TEXT
        );
    """)
    adapter.execute("""
        CREATE TABLE failed_attempt (
            id TEXT PRIMARY KEY,
            instance_id TEXT NOT NULL,
            workflow TEXT NOT NULL,
            workflow_version INTEGER NOT NULL,
            from_state TEXT NOT NULL,
            udf_name TEXT,
            error_message TEXT NOT NULL,
            details TEXT,
            worker_id TEXT,
            occurred_at TEXT NOT NULL
        );
    """)
    adapter.execute("""
        CREATE TABLE worker_heartbeat (
            worker_id TEXT PRIMARY KEY,
            last_heartbeat TEXT NOT NULL
        );
    """)
    yield adapter
    adapter.disconnect()


@pytest.fixture
def worker_adapter(sqlite_adapter: SqliteDatabaseAdapter) -> WorkerDBAdapter:
    return WorkerDBAdapter(sqlite_adapter, worker_id="worker-test-1")


# ---------------------------------------------------------------------------
# Configuration & URL Parsing
# ---------------------------------------------------------------------------
class TestDBConfig:
    def test_default_config(self):
        cfg = DBConfig()
        assert cfg.driver == "sqlite"
        assert cfg.database == ":memory:"

    def test_from_postgres_url(self):
        url = "postgresql://user:secret@db.internal:5433/prod_engine?sslmode=require"
        cfg = DBConfig.from_url(url)
        assert cfg.driver == "postgres"
        assert cfg.user == "user"
        assert cfg.password == "secret"
        assert cfg.host == "db.internal"
        assert cfg.port == 5433
        assert cfg.database == "prod_engine"
        assert cfg.options == {"sslmode": "require"}

    def test_from_sqlite_memory_url(self):
        cfg = DBConfig.from_url("sqlite:///:memory:")
        assert cfg.driver == "sqlite"
        assert cfg.database == ":memory:"

    def test_from_sqlite_file_url(self):
        cfg = DBConfig.from_url("sqlite:///data/app.db")
        assert cfg.driver == "sqlite"
        assert cfg.database == "data/app.db"

    def test_unsupported_scheme_raises(self):
        with pytest.raises(ValueError, match="Unsupported database scheme"):
            DBConfig.from_url("mysql://root:pass@localhost/db")


# ---------------------------------------------------------------------------
# SqliteDatabaseAdapter Tests
# ---------------------------------------------------------------------------
class TestSqliteDatabaseAdapter:
    def test_connection_lifecycle(self):
        adapter = SqliteDatabaseAdapter(DBConfig(driver="sqlite", database=":memory:"))
        assert not adapter.is_connected
        adapter.connect()
        assert adapter.is_connected
        assert adapter.ping()
        adapter.disconnect()
        assert not adapter.is_connected
        assert not adapter.ping()

    def test_execute_and_fetch(self, sqlite_adapter: SqliteDatabaseAdapter):
        sqlite_adapter.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT UNIQUE);")
        res = sqlite_adapter.execute("INSERT INTO users (name) VALUES (:name);", {"name": "alice"})
        assert res.rowcount == 1
        assert res.lastrowid == 1

        user = sqlite_adapter.fetch_one("SELECT * FROM users WHERE name = :name;", {"name": "alice"})
        assert user is not None
        assert user["name"] == "alice"

        all_users = sqlite_adapter.fetch_all("SELECT * FROM users ORDER BY id;")
        assert len(all_users) == 1

    def test_transaction_commit(self, sqlite_adapter: SqliteDatabaseAdapter):
        sqlite_adapter.execute("CREATE TABLE items (id TEXT PRIMARY KEY, val TEXT);")

        with sqlite_adapter.transaction() as tx:
            tx.execute("INSERT INTO items VALUES ('k1', 'v1');")
            tx.execute("INSERT INTO items VALUES ('k2', 'v2');")

        rows = sqlite_adapter.fetch_all("SELECT * FROM items;")
        assert len(rows) == 2

    def test_transaction_rollback_on_error(self, sqlite_adapter: SqliteDatabaseAdapter):
        sqlite_adapter.execute("CREATE TABLE items2 (id TEXT PRIMARY KEY, val TEXT);")

        with pytest.raises(ValueError, match="simulated failure"):
            with sqlite_adapter.transaction() as tx:
                tx.execute("INSERT INTO items2 VALUES ('k1', 'v1');")
                raise ValueError("simulated failure")

        rows = sqlite_adapter.fetch_all("SELECT * FROM items2;")
        assert len(rows) == 0

    def test_savepoint_rollback(self, sqlite_adapter: SqliteDatabaseAdapter):
        sqlite_adapter.execute("CREATE TABLE items3 (id TEXT PRIMARY KEY, val TEXT);")

        with sqlite_adapter.transaction() as tx:
            tx.execute("INSERT INTO items3 VALUES ('k1', 'v1');")
            tx.savepoint("sp1")
            tx.execute("INSERT INTO items3 VALUES ('k2', 'v2');")
            tx.rollback_to_savepoint("sp1")

        rows = sqlite_adapter.fetch_all("SELECT * FROM items3;")
        assert len(rows) == 1
        assert rows[0]["id"] == "k1"

    def test_constraint_violation(self, sqlite_adapter: SqliteDatabaseAdapter):
        sqlite_adapter.execute("CREATE TABLE unique_keys (key TEXT PRIMARY KEY);")
        sqlite_adapter.execute("INSERT INTO unique_keys VALUES ('a');")

        with pytest.raises(ConstraintViolationError):
            sqlite_adapter.execute("INSERT INTO unique_keys VALUES ('a');")


# ---------------------------------------------------------------------------
# PostgresDatabaseAdapter Tests
# ---------------------------------------------------------------------------
class TestPostgresDatabaseAdapter:
    def test_driver_missing_raises_error(self):
        with patch("workflow_engine.db.postgres._PSYCOPG_VERSION", 0):
            adapter = PostgresDatabaseAdapter(DBConfig(driver="postgres", database="test"))
            with pytest.raises(DriverNotInstalledError, match="PostgreSQL driver is not installed"):
                adapter.connect()

    def test_named_param_formatting(self):
        from workflow_engine.db.postgres import _format_sql_and_params
        sql = "SELECT * FROM t WHERE id = :id AND status = :status;"
        params = {"id": 123, "status": "active"}
        fmt_sql, fmt_params = _format_sql_and_params(sql, params)
        assert "%(id)s" in fmt_sql
        assert "%(status)s" in fmt_sql
        assert fmt_params == params


# ---------------------------------------------------------------------------
# WorkerDBAdapter Tests (The Worker Adapter Pattern)
# ---------------------------------------------------------------------------
class TestWorkerDBAdapter:
    def test_satisfies_port_protocol(self, worker_adapter: WorkerDBAdapter):
        assert isinstance(worker_adapter, WorkerDatabasePort)

    def test_claim_due_timers(self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter):
        now = datetime.now(timezone.utc)
        past = (now - timedelta(minutes=5)).isoformat()
        future = (now + timedelta(minutes=10)).isoformat()

        # Insert 3 timers: 2 due (past), 1 not due (future)
        sqlite_adapter.execute("""
            INSERT INTO state_timer (id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, status)
            VALUES
                ('t-1', 'inst-1', 'DocApp', 1, 'Review', 'entry-1', :past1, 'pending'),
                ('t-2', 'inst-2', 'DocApp', 1, 'Review', 'entry-2', :past2, 'pending'),
                ('t-3', 'inst-3', 'DocApp', 1, 'Review', 'entry-3', :future, 'pending');
        """, {"past1": past, "past2": past, "future": future})

        # Worker claims due timers
        claimed = worker_adapter.claim_due_timers(limit=10, due_before=now)
        assert len(claimed) == 2
        assert {t.timer_id for t in claimed} == {"t-1", "t-2"}
        assert all(t.workflow == "DocApp" for t in claimed)
        assert all(t.attempts == 1 for t in claimed)

        # In DB, their status must now be in_progress
        row1 = sqlite_adapter.fetch_one("SELECT status, claimed_by FROM state_timer WHERE id = 't-1';")
        assert row1["status"] == "in_progress"
        assert row1["claimed_by"] == worker_adapter.worker_id

        # Future timer is untouched
        row3 = sqlite_adapter.fetch_one("SELECT status FROM state_timer WHERE id = 't-3';")
        assert row3["status"] == "pending"

    def test_concurrent_worker_claims_no_overlap(self, sqlite_adapter: SqliteDatabaseAdapter):
        now = datetime.now(timezone.utc)
        past = (now - timedelta(minutes=1)).isoformat()

        # Seed 3 due timers
        for i in range(1, 4):
            sqlite_adapter.execute("""
                INSERT INTO state_timer (id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, status)
                VALUES (:id, :inst, 'Workflow', 1, 'StateA', 'entry-tok', :due, 'pending');
            """, {"id": f"timer-{i}", "inst": f"inst-{i}", "due": past})

        w1 = WorkerDBAdapter(sqlite_adapter, worker_id="worker-A")
        w2 = WorkerDBAdapter(sqlite_adapter, worker_id="worker-B")

        # Worker 1 claims with limit 2
        claimed_w1 = w1.claim_due_timers(limit=2, due_before=now)
        assert len(claimed_w1) == 2

        # Worker 2 claims remaining
        claimed_w2 = w2.claim_due_timers(limit=2, due_before=now)
        assert len(claimed_w2) == 1

        # No timer was claimed twice
        ids_w1 = {t.timer_id for t in claimed_w1}
        ids_w2 = {t.timer_id for t in claimed_w2}
        assert ids_w1.isdisjoint(ids_w2)

    def test_complete_timer(self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter):
        now = datetime.now(timezone.utc)
        sqlite_adapter.execute("""
            INSERT INTO state_timer (id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, status, claimed_by)
            VALUES ('t-complete', 'inst-1', 'WF', 1, 'S', 'e', :due, 'in_progress', :wid);
        """, {"due": now.isoformat(), "wid": worker_adapter.worker_id})

        worker_adapter.complete_timer("t-complete")
        row = sqlite_adapter.fetch_one("SELECT status, completed_at FROM state_timer WHERE id = 't-complete';")
        assert row["status"] == "completed"
        assert row["completed_at"] is not None

    def test_fail_timer_with_retry(self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter):
        now = datetime.now(timezone.utc)
        sqlite_adapter.execute("""
            INSERT INTO state_timer (id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, status, claimed_by)
            VALUES ('t-fail', 'inst-1', 'WF', 1, 'S', 'e', :due, 'in_progress', :wid);
        """, {"due": now.isoformat(), "wid": worker_adapter.worker_id})

        next_retry = now + timedelta(seconds=30)
        worker_adapter.fail_timer("t-fail", error="Network timeout", next_retry_at=next_retry)

        row = sqlite_adapter.fetch_one("SELECT status, due_at, claimed_by, last_error FROM state_timer WHERE id = 't-fail';")
        assert row["status"] == "pending"  # Re-armed
        assert row["claimed_by"] is None   # Unclaimed
        assert row["last_error"] == "Network timeout"

    def test_fail_timer_final(self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter):
        now = datetime.now(timezone.utc)
        sqlite_adapter.execute("""
            INSERT INTO state_timer (id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, status, claimed_by)
            VALUES ('t-dead', 'inst-1', 'WF', 1, 'S', 'e', :due, 'in_progress', :wid);
        """, {"due": now.isoformat(), "wid": worker_adapter.worker_id})

        worker_adapter.fail_timer("t-dead", error="Max retries reached")
        row = sqlite_adapter.fetch_one("SELECT status, failed_at, last_error FROM state_timer WHERE id = 't-dead';")
        assert row["status"] == "failed"
        assert row["failed_at"] is not None

    def test_per_03_failed_attempt_persists_outside_rolled_back_transaction(
        self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter
    ):
        """PER-03: When a transaction rolls back, record_failed_attempt still persists."""
        sqlite_adapter.execute("CREATE TABLE orders (id TEXT PRIMARY KEY);")

        # Simulate a transaction that crashes
        with pytest.raises(RuntimeError, match="UDF crashed"):
            with sqlite_adapter.transaction() as tx:
                tx.execute("INSERT INTO orders VALUES ('order-1');")
                # Main work fails and triggers an exception
                raise RuntimeError("UDF crashed")

        # In exception handler outside the rolled back transaction:
        attempt_id = worker_adapter.record_failed_attempt(
            instance_id="inst-123",
            workflow="OrderProcess",
            version=2,
            from_state="Payment",
            udf_name="charge_card",
            error="RuntimeError: UDF crashed",
            details={"card_last4": "1234"},
        )

        # Orders table rolled back (empty)
        assert sqlite_adapter.fetch_all("SELECT * FROM orders;") == []

        # But failed attempt row exists!
        attempt = sqlite_adapter.fetch_one("SELECT * FROM failed_attempt WHERE id = :id;", {"id": attempt_id})
        assert attempt is not None
        assert attempt["instance_id"] == "inst-123"
        assert attempt["udf_name"] == "charge_card"
        assert "UDF crashed" in attempt["error_message"]

    def test_release_stale_timers(self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter):
        now = datetime.now(timezone.utc)
        old_claim = (now - timedelta(minutes=10)).isoformat()

        sqlite_adapter.execute("""
            INSERT INTO state_timer (id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, status, claimed_by, claimed_at)
            VALUES ('t-stale', 'inst-x', 'WF', 1, 'S', 'e', :now, 'in_progress', 'crashed-worker', :claimed_at);
        """, {"now": now.isoformat(), "claimed_at": old_claim})

        released = worker_adapter.release_stale_timers(timeout_seconds=300.0)
        assert released == 1

        row = sqlite_adapter.fetch_one("SELECT status, claimed_by FROM state_timer WHERE id = 't-stale';")
        assert row["status"] == "pending"
        assert row["claimed_by"] is None

    def test_heartbeat(self, sqlite_adapter: SqliteDatabaseAdapter, worker_adapter: WorkerDBAdapter):
        worker_adapter.heartbeat()
        row = sqlite_adapter.fetch_one(
            "SELECT worker_id, last_heartbeat FROM worker_heartbeat WHERE worker_id = :wid;",
            {"wid": worker_adapter.worker_id},
        )
        assert row is not None
        assert row["worker_id"] == worker_adapter.worker_id


# ---------------------------------------------------------------------------
# Factory Tests
# ---------------------------------------------------------------------------
class TestFactory:
    def test_create_db_adapter_default(self):
        adapter = create_db_adapter()
        assert isinstance(adapter, SqliteDatabaseAdapter)
        assert adapter.dialect == "sqlite"

    def test_create_db_adapter_sqlite_url(self):
        adapter = create_db_adapter("sqlite:///:memory:")
        assert isinstance(adapter, SqliteDatabaseAdapter)

    def test_create_db_adapter_postgres_url(self):
        adapter = create_db_adapter("postgresql://localhost/testdb")
        assert isinstance(adapter, PostgresDatabaseAdapter)
        assert adapter.dialect == "postgresql"

    def test_create_worker_adapter(self, sqlite_adapter: SqliteDatabaseAdapter):
        w = create_worker_adapter(sqlite_adapter, worker_id="custom-worker")
        assert isinstance(w, WorkerDBAdapter)
        assert w.worker_id == "custom-worker"
        assert w.db is sqlite_adapter
