"""The contract every DefinitionStore adapter must pass.

Your PostgreSQL adapter, or any other, proves itself like this:

    # tests/test_postgres_definition_store.py
    import pytest
    from workflow_engine.versioning.contract import StoreContract

    class TestPostgresDefinitionStore(StoreContract):
        @pytest.fixture
        def store(self):
            ...  # return a store on a clean, empty workflow_definition table

The `store` fixture must give every test a fresh, EMPTY store.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.versioning.errors import (
    DefinitionImmutable,
    DefinitionNotFound,
    DraftAlreadyExists,
    InvalidDefinition,
    InvalidStatusTransition,
    StatusConflict,
    VersionConflict,
)
from workflow_engine.versioning.model import DefinitionRef, Status, thaw

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def make_body(name: str = "Doc", version: int = 1, **extra) -> dict:
    return {"name": name, "version": version,
            "states": [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True}],
            "transitions": [{"from": "A", "targets": ["B"], "udf": "go", "trigger": "manual",
                             "action": "go", "allowedRoles": ["r"]}],
            **extra}


class StoreContract:
    @pytest.fixture
    def store(self):
        raise NotImplementedError("override the `store` fixture: return a fresh, empty store")

    # ------------------------------------------------------------ create and read
    def test_contract_insert_creates_a_draft_that_get_returns(self, store):
        body = make_body()
        stored = store.insert_draft("Doc", 1, body, at=at(0))
        assert stored.status is Status.DRAFT and stored.ref == DefinitionRef("Doc", 1)
        got = store.get(DefinitionRef("Doc", 1))
        assert thaw(got.body) == body
        assert got.info.created_at == at(0) and got.info.updated_at == at(0)
        assert got.info.published_at is None and got.info.retired_at is None

    def test_contract_get_of_unknown_returns_none(self, store):
        assert store.get(DefinitionRef("Nope", 1)) is None

    def test_contract_same_version_twice_conflicts(self, store):
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        with pytest.raises(VersionConflict):
            store.insert_draft("Doc", 1, make_body(), at=at(1))

    def test_contract_a_workflow_has_at_most_one_draft(self, store):
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        with pytest.raises(DraftAlreadyExists):
            store.insert_draft("Doc", 2, make_body(version=2), at=at(1))
        store.insert_draft("Other", 1, make_body("Other"), at=at(2))  # other workflows are independent

    def test_contract_a_new_draft_is_allowed_once_the_old_one_is_published(self, store):
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        store.transition([DefinitionRef("Doc", 1)], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(1))
        store.insert_draft("Doc", 2, make_body(version=2), at=at(2))

    @pytest.mark.parametrize("name, version, body_overrides", [
        ("Doc", 1, {"name": "Other"}),
        ("Doc", 1, {"version": 2}),
        ("Doc", 1, {"version": True}),
    ])
    def test_contract_body_must_agree_with_its_name_and_version(self, store, name, version, body_overrides):
        with pytest.raises(InvalidDefinition):
            store.insert_draft(name, version, {**make_body(), **body_overrides}, at=at(0))

    def test_contract_listing(self, store):
        store.insert_draft("B", 1, make_body("B"), at=at(0))
        store.insert_draft("A", 1, make_body("A"), at=at(1))
        store.transition([DefinitionRef("A", 1)], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(2))
        store.insert_draft("A", 2, make_body("A", 2), at=at(3))
        assert store.list_names() == ["A", "B"]
        assert [(i.version, i.status) for i in store.list_versions("A")] == [
            (1, Status.PUBLISHED), (2, Status.DRAFT)]
        assert store.list_versions("Nope") == []

    # ------------------------------------------------------------ drafts are editable
    def test_contract_update_draft_replaces_the_body(self, store):
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        new_body = make_body(extra_field="changed")
        stored = store.update_draft(DefinitionRef("Doc", 1), new_body, at=at(5))
        assert thaw(store.get(DefinitionRef("Doc", 1)).body) == new_body
        assert stored.info.updated_at == at(5) and stored.info.created_at == at(0)

    def test_contract_update_of_unknown_draft_raises(self, store):
        with pytest.raises(DefinitionNotFound):
            store.update_draft(DefinitionRef("Nope", 1), make_body("Nope"), at=at(0))

    # ------------------------------------------------------------ PER-02 draft revisions
    def test_contract_each_draft_write_is_recorded_as_a_revision(self, store):
        """Draft edits used to overwrite silently; every write is now a revision."""
        ref = DefinitionRef("Doc", 1)
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        store.update_draft(ref, make_body(edit=1), at=at(1))
        store.update_draft(ref, make_body(edit=2), at=at(2))

        revisions = store.list_draft_revisions(ref)
        assert [r.revision for r in revisions] == [1, 2, 3]
        # the successive bodies are preserved, not overwritten
        assert "edit" not in revisions[0].body
        assert revisions[1].body["edit"] == 1
        assert revisions[2].body["edit"] == 2
        assert [r.at for r in revisions] == [at(0), at(1), at(2)]

    def test_contract_revisions_of_a_version_with_none_are_empty(self, store):
        assert store.list_draft_revisions(DefinitionRef("Nope", 1)) == []

    def test_contract_publishing_does_not_remove_draft_revisions(self, store):
        ref = DefinitionRef("Doc", 1)
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        store.update_draft(ref, make_body(edit=1), at=at(1))
        store.transition([ref], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(2))
        assert len(store.list_draft_revisions(ref)) == 2

    # ------------------------------------------------------------ VER-02: immutability
    def test_contract_published_definitions_cannot_be_updated(self, store):
        ref = DefinitionRef("Doc", 1)
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        store.transition([ref], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(1))
        with pytest.raises(DefinitionImmutable):
            store.update_draft(ref, make_body(sneaky="edit"), at=at(2))
        assert "sneaky" not in store.get(ref).body

    def test_contract_retired_definitions_cannot_be_updated(self, store):
        ref = DefinitionRef("Doc", 1)
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        store.transition([ref], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(1))
        store.transition([ref], expected=Status.PUBLISHED, new=Status.RETIRED, at=at(2))
        with pytest.raises(DefinitionImmutable):
            store.update_draft(ref, make_body(sneaky="edit"), at=at(3))

    def test_contract_the_returned_body_cannot_change_the_store(self, store):
        original = make_body()
        stored = store.insert_draft("Doc", 1, original, at=at(0))
        for attempt in (lambda: stored.body.__setitem__("hacked", True),
                        lambda: stored.body["states"].append({"name": "X"})):
            try:
                attempt()
            except (TypeError, AttributeError):
                pass  # a read-only body is fine; a copy that can be changed is fine too
        assert thaw(store.get(DefinitionRef("Doc", 1)).body) == original

    # ------------------------------------------------------------ status transitions
    def test_contract_publish_and_retire_set_their_timestamps_and_keep_the_body(self, store):
        ref = DefinitionRef("Doc", 1)
        body = make_body()
        store.insert_draft("Doc", 1, body, at=at(0))
        [published] = store.transition([ref], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(1))
        assert published.status is Status.PUBLISHED
        assert published.info.published_at == at(1) and published.info.updated_at == at(1)
        [retired] = store.transition([ref], expected=Status.PUBLISHED, new=Status.RETIRED, at=at(2))
        assert retired.status is Status.RETIRED
        assert retired.info.retired_at == at(2) and retired.info.published_at == at(1)
        assert thaw(store.get(ref).body) == body

    def test_contract_wrong_expected_status_conflicts_and_changes_nothing(self, store):
        a, b = DefinitionRef("A", 1), DefinitionRef("B", 1)
        store.insert_draft("A", 1, make_body("A"), at=at(0))
        store.insert_draft("B", 1, make_body("B"), at=at(1))
        store.transition([a], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(2))
        with pytest.raises(StatusConflict):  # b is fine, a is already published: all or nothing
            store.transition([b, a], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(3))
        assert store.get(b).status is Status.DRAFT

    def test_contract_missing_ref_raises_and_changes_nothing(self, store):
        a = DefinitionRef("A", 1)
        store.insert_draft("A", 1, make_body("A"), at=at(0))
        with pytest.raises(DefinitionNotFound):
            store.transition([a, DefinitionRef("Ghost", 1)], expected=Status.DRAFT, new=Status.PUBLISHED, at=at(1))
        assert store.get(a).status is Status.DRAFT

    @pytest.mark.parametrize("expected, new", [
        (Status.DRAFT, Status.RETIRED), (Status.PUBLISHED, Status.DRAFT),
        (Status.RETIRED, Status.PUBLISHED), (Status.RETIRED, Status.DRAFT),
        (Status.DRAFT, Status.DRAFT),
    ])
    def test_contract_only_draft_to_published_to_retired_is_allowed(self, store, expected, new):
        store.insert_draft("Doc", 1, make_body(), at=at(0))
        with pytest.raises(InvalidStatusTransition):
            store.transition([DefinitionRef("Doc", 1)], expected=expected, new=new, at=at(1))

    def test_contract_transition_returns_records_in_the_order_given(self, store):
        store.insert_draft("A", 1, make_body("A"), at=at(0))
        store.insert_draft("B", 1, make_body("B"), at=at(1))
        done = store.transition([DefinitionRef("B", 1), DefinitionRef("A", 1)],
                                expected=Status.DRAFT, new=Status.PUBLISHED, at=at(2))
        assert [d.name for d in done] == ["B", "A"]
