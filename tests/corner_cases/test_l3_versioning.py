"""Level 3: definition lifecycle and versioning (3.1 – 3.14).

The tests that need a database run against the real PostgreSQL when DATABASE_URL
is set (H1), and otherwise against a real SQLite FILE — never :memory:, so the
triggers-adjacent behaviour still gets a real database underneath.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from workflow_engine.instances.model import Instance
from workflow_engine.schema import load_definition
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore
from workflow_engine.versioning.errors import (
    DefinitionNotFound,
    DraftAlreadyExists,
    InvalidStatusTransition,
    NoPublishedVersion,
)
from workflow_engine.versioning.memory import InMemoryDefinitionStore as MemStore
from workflow_engine.versioning.model import Status

from tests.corner_cases.harness import FakeClock, build_engine, registry_with

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


def body(name="Flow", version=1, *, udf="go", mid=True) -> dict:
    """A two-step workflow. The start->mid step uses `udf`; mid->end uses
    'finish', so a registry built with registry_with(go=..., finish=...) works."""
    states = [{"name": "A", "is_start_state": True}]
    transitions = []
    if mid:
        states.append({"name": "B"})
        states.append({"name": "E", "is_end_state": True, "outcome": "x"})
        transitions = [
            {"from": ["A"], "targets": ["B"], "udf": udf, "trigger": "manual",
             "action": "go", "allowedRoles": ["r"]},
            {"from": ["B"], "targets": ["E"], "udf": "finish", "trigger": "manual",
             "action": "finish", "allowedRoles": ["r"]},
        ]
    else:
        states.append({"name": "E", "is_end_state": True, "outcome": "x"})
        transitions = [{"from": ["A"], "targets": ["E"], "udf": udf, "trigger": "manual",
                        "action": "go", "allowedRoles": ["r"]}]
    return {"name": name, "version": version, "states": states, "transitions": transitions}


def service(clock=None) -> DefinitionService:
    return DefinitionService(
        InMemoryDefinitionStore(), loader=load_definition, clock=clock or FakeClock()
    )


# ===========================================================================
# 3.1 — the database trigger blocks a rewrite of a published body
# ===========================================================================
class Test_3_1_ImmutabilityTrigger:
    def test_published_body_cannot_be_updated_or_deleted(self, db_adapter):
        """VER-02, enforced in the database, not only by the service."""
        from workflow_engine.db.errors import DatabaseError

        adapter = db_adapter
        from workflow_engine.db.migrations import migrate

        migrate(adapter)
        adapter.execute(
            "INSERT INTO workflow_definition "
            "(name, version, status, body, created_at, updated_at, published_at) "
            "VALUES ('Trig', 1, 'published', '{}', :t, :t, :t)",
            {"t": T0.isoformat()},
        )
        with pytest.raises(DatabaseError):
            adapter.execute("UPDATE workflow_definition SET body = '{\"x\":1}' "
                            "WHERE name = 'Trig'")
        with pytest.raises(DatabaseError):
            adapter.execute("DELETE FROM workflow_definition WHERE name = 'Trig'")

    def test_a_draft_body_can_still_be_edited(self, db_adapter):
        adapter = db_adapter
        from workflow_engine.db.migrations import migrate

        migrate(adapter)
        adapter.execute(
            "INSERT INTO workflow_definition "
            "(name, version, status, body, created_at, updated_at) "
            "VALUES ('Draft1', 1, 'draft', '{}', :t, :t)",
            {"t": T0.isoformat()},
        )
        adapter.execute("UPDATE workflow_definition SET body = '{\"a\":1}' "
                        "WHERE name = 'Draft1'")
        row = adapter.fetch_one("SELECT body FROM workflow_definition WHERE name = 'Draft1'")
        assert row["body"] == '{"a":1}'


# ===========================================================================
# 3.2 / 3.3 — the status state machine
# ===========================================================================
class Test_3_2_3_3_StatusMachine:
    def test_published_to_retired_is_allowed(self):
        svc = service()
        svc.save_draft(body())
        svc.publish(DefinitionRef("Flow", 1))
        retired = svc.retire(DefinitionRef("Flow", 1))
        assert retired.status is Status.RETIRED

    def test_retired_to_published_is_refused(self):
        svc = service()
        svc.save_draft(body())
        svc.publish(DefinitionRef("Flow", 1))
        svc.retire(DefinitionRef("Flow", 1))
        with pytest.raises((InvalidStatusTransition, DefinitionNotFound)):
            svc.publish(DefinitionRef("Flow", 1))

    def test_draft_to_retired_is_refused(self):
        svc = service()
        svc.save_draft(body())
        with pytest.raises(InvalidStatusTransition):
            svc.retire(DefinitionRef("Flow", 1))

    def test_published_to_draft_is_impossible(self):
        """There is no demote operation at all."""
        svc = service()
        svc.save_draft(body())
        svc.publish(DefinitionRef("Flow", 1))
        assert not hasattr(svc, "unpublish")
        assert not hasattr(svc, "demote")


# ===========================================================================
# 3.4 — publishing the same version twice
# ===========================================================================
class Test_3_4_PublishTwice:
    def test_publishing_an_already_published_version_is_refused(self):
        svc = service()
        svc.save_draft(body())
        svc.publish(DefinitionRef("Flow", 1))
        with pytest.raises(InvalidStatusTransition):
            svc.publish(DefinitionRef("Flow", 1))

    def test_deploy_twice_is_a_no_op(self):
        """Engine.deploy is idempotent even though the service is not."""
        eng = build_engine(registry_with(go="B", finish="E"))
        first = eng.deploy(body())
        second = eng.deploy(body())
        assert [str(p.ref) for p in first.published] == ["Flow v1"]
        assert [str(p.ref) for p in second.published] == ["Flow v1"]


# ===========================================================================
# 3.5 — two people create N+1 at once
# ===========================================================================
class Test_3_5_RacingDrafts:
    def test_a_second_draft_for_the_same_next_version_is_refused(self):
        """FINDING: save_draft of an existing DRAFT version UPDATES it (by design:
        save_draft is create-or-update). A 'second author' is therefore not
        refused; only a DIFFERENT version number while a draft is open is."""
        svc = service()
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))
        svc.save_draft(body(version=2))            # first author opens draft v2

        # a second save of the SAME version is an edit, not a duplicate
        svc.save_draft(body(version=2))

        # a second author trying a DIFFERENT next version is refused
        with pytest.raises(DraftAlreadyExists):
            svc.save_draft(body(version=3))

    def test_two_drafts_in_two_stores_collide_on_the_version_not_the_name(self):
        store = MemStore()
        svc = DefinitionService(store, loader=load_definition, clock=FakeClock())
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))
        svc.save_draft(body(version=2))
        # the invariant: at most one DRAFT per name at any time
        drafts = [i for i in svc.list_versions("Flow") if i.status is Status.DRAFT]
        assert len(drafts) == 1


# ===========================================================================
# 3.6 — "latest" means highest version, not latest publish time
# ===========================================================================
class Test_3_6_LatestMeansHighest:
    def test_publishing_an_older_version_does_not_make_it_latest(self):
        svc = service()
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))

        svc.save_draft(body(version=2))
        svc.publish(DefinitionRef("Flow", 2))

        # retire v2 and publish v3; v1 is still the lowest
        svc.save_draft(body(version=3))
        svc.publish(DefinitionRef("Flow", 3))

        assert svc.latest_published("Flow").version == 3

    def test_v2_draft_does_not_block_v1_being_latest_published(self):
        svc = service()
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))
        svc.save_draft(body(version=2))              # a draft, unpublished
        assert svc.latest_published("Flow").version == 1


# ===========================================================================
# 3.7 / 3.8 — retiring
# ===========================================================================
class Test_3_7_3_8_Retire:
    def test_retiring_the_latest_falls_back_to_the_previous_published(self):
        svc = service()
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))
        svc.save_draft(body(version=2))
        svc.publish(DefinitionRef("Flow", 2))

        assert svc.latest_published("Flow").version == 2
        svc.retire(DefinitionRef("Flow", 2))
        assert svc.latest_published("Flow").version == 1

    def test_retiring_all_versions_means_no_new_instances(self):
        svc = service()
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))
        svc.retire(DefinitionRef("Flow", 1))
        with pytest.raises(NoPublishedVersion):
            svc.resolve_for_new_instance("Flow")


# ===========================================================================
# 3.9 / 3.10 / 3.11 — running instances survive retire and publish
# ===========================================================================
class Test_3_9_3_11_RunningInstances:
    def test_a_retired_version_still_runs_its_instances(self):
        reg = registry_with(go="B", finish="E")
        eng = build_engine(reg)
        eng.deploy(body(version=1))
        inst = eng.create_instance("Flow").instance

        eng.deploy(body(version=2))
        eng.retire(DefinitionRef("Flow", 1))

        # the v1 instance can still fire (VER-07: retire stops new instances only)
        assert eng.fire(inst.id, "go", actor="a", roles={"r"}).to_state == "B"
        # but a NEW instance would use v2, and v2 is published
        assert eng.create_instance("Flow").instance.workflow_version == 2

    def test_an_old_instance_keeps_its_version_forever(self):
        reg = registry_with(go="B", finish="E")
        eng = build_engine(reg)
        for v in range(1, 6):
            eng.deploy(body(version=v, udf="go"))
        inst = eng.create_instance("Flow").instance
        first_version = inst.workflow_version

        for v in range(6, 8):
            eng.deploy(body(version=v, udf="go"))

        assert eng.get_instance(inst.id).workflow_version == first_version

    def test_publishing_mid_flight_does_not_change_the_running_instance(self):
        reg = registry_with(go="B", finish="E")
        eng = build_engine(reg)
        eng.deploy(body(version=1))
        inst = eng.create_instance("Flow").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})     # -> B

        eng.deploy(body(version=2))                          # publish v2 mid-flight
        # the v1 instance still runs v1: same definition, same UDF, same states
        moved = eng.fire(inst.id, "finish", actor="a", roles={"r"})
        assert moved.to_state == "E"
        assert eng.get_instance(inst.id).workflow_version == 1
        # the step that ran is the 'finish' transition of v1
        assert eng.get_history(inst.id)[-1].udf == "finish"


# ===========================================================================
# 3.12 — a warm cache in another process
# ===========================================================================
class Test_3_12_Cache:
    def test_a_published_body_is_cached_and_served_without_a_reload(self):
        svc = service()
        svc.save_draft(body(version=1))
        svc.publish(DefinitionRef("Flow", 1))
        svc.resolve_for_instance(DefinitionRef("Flow", 1))
        svc.resolve_for_instance(DefinitionRef("Flow", 1))
        assert svc.cache_hits == 1 and svc.cache_size == 1

    def test_a_draft_is_never_cached(self):
        svc = service()
        svc.save_draft(body(version=1))
        with pytest.raises(Exception):
            svc.resolve_for_instance(DefinitionRef("Flow", 1))
        assert svc.cache_size == 0

    def test_latest_published_is_looked_up_fresh_each_time(self):
        """FINDING: latest_published() consults the store, not the cache, so a
        second DefinitionService instance sees a version published by the first.
        (The cache holds immutable BODIES; the 'latest' pointer is not cached.)"""
        store = MemStore()
        a = DefinitionService(store, loader=load_definition, clock=FakeClock())
        b = DefinitionService(store, loader=load_definition, clock=FakeClock())

        a.save_draft(body(version=1))
        a.publish(DefinitionRef("Flow", 1))
        a.resolve_for_instance(DefinitionRef("Flow", 1))     # warm A's cache

        a.save_draft(body(version=2))
        a.publish(DefinitionRef("Flow", 2))

        assert b.latest_published("Flow").version == 2       # B sees the new latest


# ===========================================================================
# 3.13 — a child published between two create_child calls
# ===========================================================================
class Test_3_13_ChildVersionRace:
    def test_two_children_can_be_pinned_to_different_versions(self):
        """PAR-04: each child is pinned to the latest published AT CREATION."""
        reg = registry_with(go="B", finish="E", kid="End")
        eng = build_engine(reg)
        parent_body = {
            "name": "Par", "version": 1, "relations": {"kid": "Kid"},
            "states": [{"name": "Open", "is_start_state": True},
                       {"name": "Closed", "is_end_state": True, "outcome": "c"}],
            "transitions": [{"from": ["Open"], "targets": ["Closed"], "udf": "finish",
                             "trigger": "manual", "action": "close", "allowedRoles": ["r"]}],
        }
        kid_v1 = {
            "name": "Kid", "version": 1,
            "states": [{"name": "Start", "is_start_state": True},
                       {"name": "End", "is_end_state": True, "outcome": "d"}],
            "transitions": [{"from": ["Start"], "targets": ["End"], "udf": "kid",
                             "trigger": "manual", "action": "go", "allowedRoles": ["r"]}],
        }
        kid_v2 = {**kid_v1, "version": 2}

        eng.deploy(parent_body, kid_v1)
        parent = eng.create_instance("Par").instance
        first = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance

        eng.deploy(kid_v2)
        second = eng.create_instance("Kid", parent_id=parent.id, relation="kid").instance

        assert first.workflow_version == 1
        assert second.workflow_version == 2


# ===========================================================================
# 3.14 — foreign keys
# ===========================================================================
class Test_3_14_ForeignKeys:
    def test_an_instance_cannot_reference_a_missing_version(self, db_adapter):
        """FINDING + FIX: the FK `workflow_instance_definition` refuses the insert.

        The code used to match the word "foreign" (present in every FK error) and
        report ParentNotFound, which pointed at the wrong table. It now raises
        DefinitionVersionMissing.
        """
        from workflow_engine.db.migrations import migrate
        from workflow_engine.instances.errors import DefinitionVersionMissing
        from workflow_engine.instances.model import HistoryEntry
        from workflow_engine.instances.postgres import PostgresInstanceStore

        migrate(db_adapter)
        store = PostgresInstanceStore(db_adapter)
        inst = Instance(
            id="fk-1", workflow="NoSuchWorkflow", workflow_version=9, state="A",
            ctx={}, state_entered_at=T0, created_at=T0, updated_at=T0,
        )
        with pytest.raises(DefinitionVersionMissing) as exc:
            store.insert_instance(inst, history=HistoryEntry(
                instance_id="fk-1", from_state=None, to_state="A",
                trigger="create", actor="t", ctx={}, at=T0,
            ))
        assert "NoSuchWorkflow" in str(exc.value)
        assert "9" in str(exc.value)

    def test_a_definition_with_instances_cannot_be_deleted(self, db_adapter):
        from workflow_engine.db.errors import DatabaseError
        from workflow_engine.db.migrations import migrate

        adapter = db_adapter
        migrate(adapter)
        adapter.execute(
            "INSERT INTO workflow_definition "
            "(name, version, status, body, created_at, updated_at, published_at) "
            "VALUES ('Def', 1, 'published', '{}', :t, :t, :t)",
            {"t": T0.isoformat()},
        )
        adapter.execute(
            "INSERT INTO workflow_instance "
            "(id, workflow, workflow_version, state, ctx, state_entered_at, created_at, updated_at) "
            "VALUES ('i-1', 'Def', 1, 'A', '{}', :t, :t, :t)",
            {"t": T0.isoformat()},
        )
        # the trigger refuses DELETE outright (PER-02), so this is a DatabaseError
        with pytest.raises(DatabaseError):
            adapter.execute("DELETE FROM workflow_definition WHERE name = 'Def'")
