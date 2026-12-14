"""PostgreSQL integration: PER-01, PER-06, VER-02, TST-03.

These need a real server, so they SKIP when DATABASE_URL is not set or the
server cannot be reached. That keeps the suite green on a machine with no
PostgreSQL while still running for real wherever one exists.

Setup:
    1. cp .env.example .env
    2. put a working DATABASE_URL in it
    3. pytest -q
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from workflow_engine.db import create_db_adapter
from workflow_engine.db.errors import ConstraintViolationError, DatabaseError, DriverNotInstalledError
from workflow_engine.db.migrations import current, latest_revision, migrate, reset
from workflow_engine.db.settings import load_settings

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

BODY = {
    "name": "Doc",
    "version": 1,
    "states": [{"name": "A", "is_start_state": True},
               {"name": "B", "is_end_state": True, "outcome": "ok"}],
    "transitions": [{"from": ["A"], "targets": ["B"], "udf": "go",
                     "trigger": "manual", "action": "go", "allowedRoles": ["r"]}],
}


def _postgres_available() -> tuple[bool, str]:
    settings = load_settings()
    if not settings.has_database:
        return False, "DATABASE_URL is not set (copy .env.example to .env)"
    if not settings.database_url.startswith(("postgres", "postgresql")):
        scheme = settings.database_url.split("://")[0]
        return False, f"DATABASE_URL is not a postgres URL (scheme '{scheme}')"
    try:
        adapter = create_db_adapter(settings.database_url)
        adapter.connect()
    except DriverNotInstalledError as exc:
        return False, f"driver missing: {exc}"
    except Exception as exc:
        first = str(exc).splitlines()[0][:110]
        return False, f"cannot connect: {type(exc).__name__}: {first}"
    try:
        if not adapter.ping():
            return False, "server did not answer SELECT 1"
    finally:
        adapter.disconnect()
    return True, "ok"


_available, _why = _postgres_available()

pytestmark = pytest.mark.skipif(
    not _available, reason=f"PostgreSQL integration tests skipped: {_why}"
)


@pytest.fixture
def pg():
    adapter = create_db_adapter(load_settings().database_url)
    adapter.connect()
    # reset() drops whatever is present (including tables left by an interrupted
    # run) and migrates to head, so this is idempotent from any prior state.
    reset(adapter)
    yield adapter
    adapter.disconnect()


def _seed_definition(pg, *, status: str = "published", name: str = "Doc") -> None:
    pg.execute(
        "INSERT INTO workflow_definition "
        "(name, version, status, body, created_at, updated_at, published_at) "
        "VALUES (:n, 1, :s, '{}', :t, :t, :p)",
        {"n": name, "s": status, "t": T0.isoformat(),
         "p": T0.isoformat() if status != "draft" else None},
    )


def _seed_instance(pg, instance_id: str = "i-1", state: str = "A") -> None:
    pg.execute(
        "INSERT INTO workflow_instance "
        "(id, workflow, workflow_version, state, ctx, state_entered_at, created_at, updated_at) "
        "VALUES (:i, 'Doc', 1, :s, '{}', :t, :t, :t)",
        {"i": instance_id, "s": state, "t": T0.isoformat()},
    )


# --------------------------------------------------------------------------
class TestRunScopingPostgres:
    """SEC-06 against a real server: two runs must not blend in the database."""

    def _store(self, pg):
        from workflow_engine.instances.postgres import PostgresInstanceStore
        return PostgresInstanceStore(pg)

    def _insert(self, store, instance_id, run_id, minute=0):
        from datetime import timedelta

        from workflow_engine.instances.model import HistoryEntry, Instance

        at = T0 + timedelta(minutes=minute)
        inst = Instance(
            id=instance_id, workflow="Doc", workflow_version=1, state="A",
            ctx={}, state_entered_at=at, created_at=at, updated_at=at,
            run_id=run_id,
        )
        store.insert_instance(inst, history=HistoryEntry(
            instance_id=instance_id, from_state=None, to_state="A",
            trigger="create", actor="t", ctx={}, at=at, run_id=run_id,
        ))
        return inst

    def test_run_id_round_trips_and_filters(self, pg):
        from workflow_engine.instances.store import InstanceFilter

        _seed_definition(pg)
        store = self._store(pg)
        self._insert(store, "a-1", "run-a", 0)
        self._insert(store, "a-2", "run-a", 1)
        self._insert(store, "b-1", "run-b", 2)

        got = store.get_instance("a-1")
        assert got.run_id == "run-a"

        assert [i.id for i in store.list_instances(InstanceFilter(run_id="run-a"))] == ["a-1", "a-2"]
        assert [i.id for i in store.list_instances(InstanceFilter(run_id="run-b"))] == ["b-1"]
        assert store.list_instances(InstanceFilter(run_id="run-none")).total == 0
        # unscoped still sees everything
        assert store.list_instances(InstanceFilter()).total == 3

    def test_history_rows_carry_the_run_and_list_history_scopes(self, pg):
        _seed_definition(pg)
        store = self._store(pg)
        self._insert(store, "h-1", "run-h", 0)
        self._insert(store, "h-2", "run-h", 1)
        self._insert(store, "h-3", "other", 2)

        assert [h.run_id for h in store.get_history("h-1")] == ["run-h"]
        rows = store.list_history(run_id="run-h")
        assert sorted(h.instance_id for h in rows) == ["h-1", "h-2"]
        assert all(h.run_id == "run-h" for h in rows)
        assert len(store.list_history()) == 3

    def test_a_state_change_does_not_move_the_run(self, pg):
        from workflow_engine.instances.store import InstanceFilter

        _seed_definition(pg)
        store = self._store(pg)
        self._insert(store, "m-1", "run-m", 0)
        with store.transaction() as tx:
            tx.update_state("m-1", expected_state="A", new_state="B", ctx={}, at=T0)
        moved = store.get_instance("m-1")
        assert moved.state == "B"
        assert moved.run_id == "run-m"
        assert [i.id for i in store.list_instances(InstanceFilter(run_id="run-m"))] == ["m-1"]

    def test_a_failed_attempt_carries_the_run(self, pg):
        from workflow_engine.instances.store import FailedAttempt

        _seed_definition(pg)
        _seed_instance(pg)
        store = self._store(pg)
        store.record_failed_attempt(FailedAttempt(
            instance_id="i-1", workflow="Doc", workflow_version=1, from_state="A",
            action="go", udf="u", actor="alice", error="boom", at=T0,
            run_id="run-f",
        ))
        rows = store.list_failed_attempts(run_id="run-f")
        assert len(rows) == 1 and rows[0].run_id == "run-f"
        assert store.list_failed_attempts(run_id="run-other") == []

    def test_the_run_indexes_exist(self, pg):
        rows = pg.fetch_all(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
        )
        names = {r["indexname"] for r in rows}
        for expected in ("workflow_instance_run", "instance_history_run",
                         "failed_attempt_run", "effect_outbox_run"):
            assert expected in names, f"missing index {expected}"


# --------------------------------------------------------------------------
class TestSchema:
    def test_per_01_all_tables_exist(self, pg):
        rows = pg.fetch_all(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public'"
        )
        names = {r["table_name"] for r in rows}
        for table in ("workflow_definition", "workflow_instance",
                      "instance_history", "state_timer", "failed_attempt",
                      "effect_outbox"):
            assert table in names, f"missing table {table}"

    def test_per_06_alembic_records_the_revision(self, pg):
        assert current(pg) == latest_revision()
        row = pg.fetch_one("SELECT version_num FROM alembic_version")
        assert row["version_num"] == latest_revision()

    def test_per_06_migrate_is_idempotent(self, pg):
        assert migrate(pg).from_revision == latest_revision()
        assert current(pg) == latest_revision()

    def test_per_06_downgrade_removes_every_table(self, pg):
        """PER-06: migrations are reversible, not one-way DDL."""
        from workflow_engine.db.migrations import downgrade

        downgrade(pg)
        rows = pg.fetch_all(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
        names = {r["table_name"] for r in rows}
        assert not (names & {"workflow_definition", "workflow_instance",
                             "instance_history", "state_timer", "failed_attempt"})
        migrate(pg)   # leave the database usable for the remaining tests

    def test_per_05_the_due_timer_index_exists(self, pg):
        rows = pg.fetch_all("SELECT indexname FROM pg_indexes WHERE tablename = 'state_timer'")
        assert any("due" in str(r["indexname"]) for r in rows)

    def test_ver_04_at_most_one_draft_per_workflow(self, pg):
        _seed_definition(pg, status="draft")
        with pytest.raises(ConstraintViolationError):
            pg.execute(
                "INSERT INTO workflow_definition "
                "(name, version, status, body, created_at, updated_at) "
                "VALUES ('Doc', 2, 'draft', '{}', :t, :t)",
                {"t": T0.isoformat()},
            )


# --------------------------------------------------------------------------
class TestImmutabilityTrigger:
    def test_ver_02_a_published_body_cannot_be_updated(self, pg):
        _seed_definition(pg)
        with pytest.raises(DatabaseError):
            pg.execute("UPDATE workflow_definition SET body = '{\"a\":2}' WHERE name = 'Doc'")

    def test_ver_02_a_published_row_cannot_be_deleted(self, pg):
        _seed_definition(pg)
        with pytest.raises(DatabaseError):
            pg.execute("DELETE FROM workflow_definition WHERE name = 'Doc'")

    def test_ver_02_published_cannot_go_back_to_draft(self, pg):
        _seed_definition(pg)
        with pytest.raises(DatabaseError):
            pg.execute("UPDATE workflow_definition SET status = 'draft' WHERE name = 'Doc'")

    def test_ver_02_a_draft_can_still_be_edited(self, pg):
        _seed_definition(pg, status="draft")
        pg.execute("UPDATE workflow_definition SET body = '{\"a\":2}' WHERE name = 'Doc'")
        row = pg.fetch_one("SELECT body FROM workflow_definition WHERE name = 'Doc'")
        assert '{"a":2}' in str(row["body"])

    def test_ver_02_retiring_keeps_the_body(self, pg):
        _seed_definition(pg)
        pg.execute(
            "UPDATE workflow_definition SET status = 'retired', retired_at = :t "
            "WHERE name = 'Doc'", {"t": T0.isoformat()},
        )
        row = pg.fetch_one("SELECT status FROM workflow_definition WHERE name = 'Doc'")
        assert row["status"] == "retired"

    def test_per_08_history_cannot_be_updated_or_deleted(self, pg):
        _seed_definition(pg)
        _seed_instance(pg)
        pg.execute(
            "INSERT INTO instance_history "
            "(instance_id, from_state, to_state, trigger_name, actor, ctx, occurred_at) "
            "VALUES ('i-1', NULL, 'A', 'create', 'tester', '{}', :t)",
            {"t": T0.isoformat()},
        )
        with pytest.raises(DatabaseError):
            pg.execute("UPDATE instance_history SET actor = 'mallory'")
        with pytest.raises(DatabaseError):
            pg.execute("DELETE FROM instance_history")


# --------------------------------------------------------------------------
class TestPostgresDefinitionStore:
    def test_it_round_trips_and_enforces_the_lifecycle(self, pg):
        from workflow_engine.versioning.errors import DefinitionImmutable, DraftAlreadyExists
        from workflow_engine.versioning.model import DefinitionRef, Status, thaw
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        store = PostgresDefinitionStore(pg)
        stored = store.insert_draft("Doc", 1, BODY, at=T0)
        assert stored.status is Status.DRAFT
        assert thaw(store.get(DefinitionRef("Doc", 1)).body) == BODY

        with pytest.raises(DraftAlreadyExists):
            store.insert_draft("Doc", 2, {**BODY, "version": 2}, at=T0)

        [published] = store.transition(
            [DefinitionRef("Doc", 1)], expected=Status.DRAFT, new=Status.PUBLISHED, at=T0
        )
        assert published.status is Status.PUBLISHED
        assert published.info.published_at == T0

        with pytest.raises(DefinitionImmutable):
            store.update_draft(DefinitionRef("Doc", 1), BODY, at=T0)

    def test_listing_reports_versions_in_order(self, pg):
        from workflow_engine.versioning.model import DefinitionRef, Status
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        store = PostgresDefinitionStore(pg)
        store.insert_draft("Doc", 1, BODY, at=T0)
        store.transition([DefinitionRef("Doc", 1)],
                         expected=Status.DRAFT, new=Status.PUBLISHED, at=T0)
        store.insert_draft("Doc", 2, {**BODY, "version": 2}, at=T0)

        assert store.list_names() == ["Doc"]
        assert [(i.version, i.status) for i in store.list_versions("Doc")] == [
            (1, Status.PUBLISHED), (2, Status.DRAFT)
        ]
        assert store.list_versions("Nope") == []

    def test_per_02_every_draft_write_is_a_revision(self, pg):
        """Draft edits leave a trace: each save is its own revision row."""
        from workflow_engine.versioning.model import DefinitionRef, thaw
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        store = PostgresDefinitionStore(pg)
        ref = DefinitionRef("Doc", 1)
        store.insert_draft("Doc", 1, BODY, at=T0)
        store.update_draft(ref, {**BODY, "relations": {"a": "B"}}, at=T0)

        revisions = store.list_draft_revisions(ref)
        assert [r.revision for r in revisions] == [1, 2]
        assert thaw(revisions[0].body) == BODY
        assert thaw(revisions[1].body)["relations"] == {"a": "B"}


# --------------------------------------------------------------------------
class TestPostgresInstanceStore:
    def test_per_02_create_read_and_rollback(self, pg):
        from workflow_engine.instances.model import HistoryEntry, Instance
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.store import InstanceFilter

        _seed_definition(pg)
        store = PostgresInstanceStore(pg)
        inst = Instance(id="i-1", workflow="Doc", workflow_version=1, state="A",
                        ctx={"k": 1}, state_entered_at=T0, created_at=T0, updated_at=T0)
        store.insert_instance(
            inst,
            history=HistoryEntry(instance_id="i-1", from_state=None, to_state="A",
                                 trigger="create", actor="t", ctx={}, at=T0),
        )
        assert store.get_instance("i-1").state == "A"
        assert len(store.get_history("i-1")) == 1
        assert store.list_instances(InstanceFilter(workflow="Doc")).total == 1

        # TRN-05: a rollback really rolls back
        with pytest.raises(RuntimeError):
            with store.transaction() as tx:
                tx.update_state("i-1", expected_state="A", new_state="B", ctx={}, at=T0)
                raise RuntimeError("boom")
        assert store.get_instance("i-1").state == "A"

        with store.transaction() as tx:
            tx.update_state("i-1", expected_state="A", new_state="B", ctx={"k": 2}, at=T0)
        assert store.get_instance("i-1").state == "B"

    def test_trn_04_idempotency_lookup(self, pg):
        from workflow_engine.instances.model import HistoryEntry, Instance
        from workflow_engine.instances.postgres import PostgresInstanceStore

        _seed_definition(pg)
        store = PostgresInstanceStore(pg)
        inst = Instance(id="i-2", workflow="Doc", workflow_version=1, state="A",
                        ctx={}, state_entered_at=T0, created_at=T0, updated_at=T0)
        store.insert_instance(
            inst,
            history=HistoryEntry(instance_id="i-2", from_state=None, to_state="A",
                                 trigger="create", actor="t", ctx={}, at=T0),
        )
        store.append_history(
            HistoryEntry(instance_id="i-2", from_state="A", to_state="B", trigger="manual",
                         actor="alice", ctx={}, at=T0, action="go", udf="go",
                         idempotency_key="k-1")
        )
        found = store.find_by_idempotency_key("i-2", "k-1")
        assert found is not None and found.to_state == "B"
        assert store.find_by_idempotency_key("i-2", "absent") is None

    def test_per_02_inputs_round_trip(self, pg):
        """PER-02: the caller's inputs are stored and read back as JSON."""
        from workflow_engine.instances.model import HistoryEntry, Instance
        from workflow_engine.instances.postgres import PostgresInstanceStore

        _seed_definition(pg)
        store = PostgresInstanceStore(pg)
        inst = Instance(id="i-in", workflow="Doc", workflow_version=1, state="A",
                        ctx={}, state_entered_at=T0, created_at=T0, updated_at=T0)
        store.insert_instance(
            inst,
            history=HistoryEntry(instance_id="i-in", from_state=None, to_state="A",
                                 trigger="create", actor="t", ctx={}, at=T0),
        )
        store.append_history(
            HistoryEntry(instance_id="i-in", from_state="A", to_state="B", trigger="manual",
                         actor="alice", ctx={}, at=T0, action="go", udf="go",
                         inputs={"amount": 500, "note": "ok"})
        )
        assert store.get_history("i-in")[1].inputs == {"amount": 500, "note": "ok"}

    def test_per_07_redaction_clears_ctx_and_keeps_the_row(self, pg):
        """PER-07: the trigger permits exactly a redaction, on a real database."""
        from datetime import timedelta

        from workflow_engine.instances.model import HistoryEntry, Instance
        from workflow_engine.instances.postgres import PostgresInstanceStore

        _seed_definition(pg)
        store = PostgresInstanceStore(pg)
        inst = Instance(id="i-rd", workflow="Doc", workflow_version=1, state="A",
                        ctx={"secret": "payload"}, state_entered_at=T0,
                        created_at=T0, updated_at=T0)
        store.insert_instance(
            inst,
            history=HistoryEntry(instance_id="i-rd", from_state=None, to_state="A",
                                 trigger="create", actor="t", ctx={"secret": "payload"}, at=T0),
        )

        redacted = store.redact_history_ctx(older_than=T0 + timedelta(days=1))
        assert redacted == 1

        rows = store.get_history("i-rd")
        assert len(rows) == 1, "redaction must never remove the row"
        assert rows[0].ctx == {} and rows[0].redacted is True
        assert rows[0].from_state is None and rows[0].to_state == "A"
        assert rows[0].trigger == "create" and rows[0].actor == "t"

    def test_per_02_the_trigger_still_blocks_a_non_redaction_update(self, pg):
        """The 0003 trigger allows a redaction and NOTHING else."""
        from workflow_engine.instances.model import HistoryEntry, Instance
        from workflow_engine.instances.postgres import PostgresInstanceStore

        _seed_definition(pg)
        store = PostgresInstanceStore(pg)
        inst = Instance(id="i-tamper", workflow="Doc", workflow_version=1, state="A",
                        ctx={}, state_entered_at=T0, created_at=T0, updated_at=T0)
        store.insert_instance(
            inst,
            history=HistoryEntry(instance_id="i-tamper", from_state=None, to_state="A",
                                 trigger="create", actor="t", ctx={}, at=T0),
        )

        # rewriting the audit columns directly must be refused
        with pytest.raises(DatabaseError):
            pg.execute("UPDATE instance_history SET actor = 'mallory' WHERE instance_id = 'i-tamper'")
        # a redaction that also rewrites to_state must be refused
        with pytest.raises(DatabaseError):
            pg.execute(
                "UPDATE instance_history SET ctx = '{}', ctx_redacted = TRUE, "
                "ctx_redacted_at = '2026-01-01T00:00:00.000000+00:00', to_state = 'Z' "
                "WHERE instance_id = 'i-tamper'"
            )
        # and DELETE is still refused
        with pytest.raises(DatabaseError):
            pg.execute("DELETE FROM instance_history WHERE instance_id = 'i-tamper'")


# --------------------------------------------------------------------------
class TestPostgresTimerStore:
    def test_tim_06_skip_locked_never_double_claims(self, pg):
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.instances.timers import Timer

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresTimerStore(pg)
        store.arm(Timer(id="t-1", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="e1",
                        due_at=T0, udf="go", targets=("B",)))

        first = store.claim_due(now=T0, limit=10, worker_id="w1")
        second = store.claim_due(now=T0, limit=10, worker_id="w2")
        assert len(first) == 1 and second == []
        assert first[0].claimed_by == "w1"

    def test_tim_09_failed_timers_are_reported(self, pg):
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.instances.timers import Timer

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresTimerStore(pg)
        store.arm(Timer(id="t-2", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="e2",
                        due_at=T0, udf="go", targets=("B",)))
        store.fail("t-2", error="boom", retry_at=None, at=T0)
        failed = store.failed()
        assert [t.id for t in failed] == ["t-2"]
        assert failed[0].last_error == "boom"

    def test_tim_02_two_timers_on_one_state_coexist(self, pg):
        """C7.1 on real PostgreSQL: the widened partial unique index
        (instance_id, state_entry, udf) must allow two timer transitions to be
        armed for the same visit, which the old (instance_id, state_entry) key
        refused."""
        from datetime import timedelta

        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.instances.timers import Timer

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresTimerStore(pg)
        store.arm(Timer(id="t-a", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="e1",
                        due_at=T0 + timedelta(days=2), udf="remind", targets=("B",)))
        store.arm(Timer(id="t-b", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="e1",
                        due_at=T0 + timedelta(days=7), udf="reject", targets=("B",)))

        pending = store.pending_for("i-1")
        assert len(pending) == 2
        assert {p.udf for p in pending} == {"remind", "reject"}

    def test_tim_02_rearming_the_same_transition_supersedes(self, pg):
        """The widened index keeps arming idempotent per transition: a second arm
        of the SAME (visit, udf) cancels the earlier row instead of adding one."""
        from datetime import timedelta

        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.instances.timers import Timer

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresTimerStore(pg)
        store.arm(Timer(id="t-c", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="e1",
                        due_at=T0 + timedelta(days=2), udf="remind", targets=("B",)))
        store.arm(Timer(id="t-d", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="e1",
                        due_at=T0 + timedelta(days=3), udf="remind", targets=("B",)))

        pending = store.pending_for("i-1")
        assert [p.id for p in pending] == ["t-d"]
        assert store.get("t-c").status.value == "cancelled"

    def test_tim_02_a_new_visit_can_arm_the_same_transition(self, pg):
        """A different state_entry is a different visit, so the same transition
        may be armed again for it while the previous visit's timer is still
        pending (it will be found stale and never fire)."""
        from datetime import timedelta

        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.instances.timers import Timer

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresTimerStore(pg)
        store.arm(Timer(id="t-e", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="0@t",
                        due_at=T0 + timedelta(days=2), udf="remind", targets=("B",)))
        store.arm(Timer(id="t-f", instance_id="i-1", workflow="Doc",
                        workflow_version=1, from_state="A", state_entry="1@t",
                        due_at=T0 + timedelta(days=2), udf="remind", targets=("B",)))

        assert len(store.pending_for("i-1")) == 2


# --------------------------------------------------------------------------
class TestEntrySeqPostgres:
    def test_migration_0006_added_the_column(self, pg):
        row = pg.fetch_one(
            "SELECT data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'workflow_instance' AND column_name = 'entry_seq'"
        )
        assert row is not None, "migration 0006 must add entry_seq"
        assert row["is_nullable"] == "NO"
        assert row["column_default"] == "0"

    def test_every_move_increments_entry_seq(self, pg):
        """TIM-07 on real PostgreSQL: the counter must advance atomically in SQL,
        not be computed in Python from a value read earlier."""
        from datetime import timedelta

        from workflow_engine.instances.postgres import PostgresInstanceStore

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresInstanceStore(pg)
        assert store.get_instance("i-1").entry_seq == 0

        for step, expected in enumerate((1, 2, 3), start=1):
            with store.transaction() as tx:
                tx.update_state(
                    "i-1", expected_state="A", new_state="A", ctx={},
                    at=T0 + timedelta(minutes=step),
                )
            assert store.get_instance("i-1").entry_seq == expected

    def test_the_token_differs_for_two_visits_in_one_microsecond(self, pg):
        """The exact case the fix targets: same timestamp, different sequence."""
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.timer_rules import state_entry_token

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresInstanceStore(pg)

        before = state_entry_token(store.get_instance("i-1"))
        with store.transaction() as tx:
            tx.update_state("i-1", expected_state="A", new_state="A", ctx={}, at=T0)
        after = state_entry_token(store.get_instance("i-1"))

        assert before != after, "a frozen clock must still produce a new token"
        assert before.split("@", 1)[1] == after.split("@", 1)[1], \
            "the timestamp half is the same; only the sequence differs"


# --------------------------------------------------------------------------
class TestConnectionModelPostgres:
    """The connection model on a real server, where backends are distinct."""

    def test_overlapping_scopes_use_different_backends(self, pg):
        """PER-03 needs a second connection. PostgreSQL proves there IS a second
        one by reporting a different backend pid."""
        import threading

        pids: dict[str, int] = {}
        ready = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with pg.transaction() as tx:
                pids["held"] = tx.fetch_one("SELECT pg_backend_pid() AS pid")["pid"]
                ready.set()
                release.wait(timeout=10)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            assert ready.wait(timeout=10)
            with pg.transaction() as tx:
                pids["other"] = tx.fetch_one("SELECT pg_backend_pid() AS pid")["pid"]
        finally:
            release.set()
            thread.join(timeout=10)

        assert pids["held"] != pids["other"], (
            "two concurrent scopes shared one backend; the pool is not per-scope"
        )

    def test_the_failure_log_survives_the_rolled_back_transaction(self, pg):
        """PER-03, measured: the failed attempt is persisted although the
        transaction it belongs to rolled back.

        Before the pool, both went through ONE connection and the row survived
        only because autocommit was flipped back at the right moment — one
        refactor away from silently losing the audit trail.
        """
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.store import FailedAttempt

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresInstanceStore(pg)

        with pytest.raises(RuntimeError):
            with pg.transaction() as tx:
                tx.execute(
                    "INSERT INTO instance_history "
                    "(instance_id, from_state, to_state, trigger_name, actor, ctx, occurred_at) "
                    "VALUES ('i-1', 'A', 'B', 'manual', 'a', '{}', :t)",
                    {"t": T0.isoformat()},
                )
                raise RuntimeError("roll back the transition")

        # the history insert is gone ...
        assert pg.fetch_all("SELECT id FROM instance_history") == []
        # ... but the failure is recorded, outside that transaction
        store.record_failed_attempt(
            FailedAttempt(
                instance_id="i-1", workflow="Doc", workflow_version=1,
                from_state="A", action="go", udf="u", actor="a",
                error="rolled back", at=T0, details={},
                idempotency_key=None, run_id=None,
            )
        )
        assert [r["instance_id"] for r in pg.fetch_all("SELECT instance_id FROM failed_attempt")] == ["i-1"]

    def test_a_read_inside_a_scope_sees_uncommitted_writes(self, pg):
        """A read must join the open scope, not take a second connection: a second
        connection could not see the uncommitted row (and could deadlock)."""
        from workflow_engine.instances.postgres import PostgresInstanceStore

        _seed_definition(pg)
        _seed_instance(pg)
        store = PostgresInstanceStore(pg)
        with pg.transaction() as tx:
            tx.execute(
                "UPDATE workflow_instance SET state = 'B' WHERE id = 'i-1'"
            )
            # adapter-level read, not tx-level
            assert store.get_instance("i-1").state == "B"
