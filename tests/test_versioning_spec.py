"""Section 4 of tasks.md: definition lifecycle and versioning (VER-01 to VER-10).

VER-09 (explicit instance migration) is marked [later] in the spec and is not
built, so it has no tests here.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from workflow_engine.versioning import (
    DefinitionImmutable,
    DefinitionNotFound,
    DefinitionNotPublished,
    DefinitionRef,
    DefinitionService,
    DraftAlreadyExists,
    InMemoryDefinitionStore,
    InvalidDefinition,
    InvalidStatusTransition,
    InvalidVersion,
    NoPublishedVersion,
    PublishBlocked,
    StatusConflict,
    Status,
    VersionConflict,
    diff_definitions,
    thaw,
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def body(name="Doc", version=1, **extra):
    return {
        "name": name,
        "version": version,
        "states": [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True}],
        "transitions": [{"from": "A", "targets": ["B"], "udf": "go", "trigger": "manual",
                         "action": "go", "allowedRoles": ["r"]}],
        **extra,
    }


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(minutes=1)
        return self.now


class CountingStore(InMemoryDefinitionStore):
    """Counts how often the database is asked for a body."""

    def __init__(self):
        super().__init__()
        self.get_calls = 0

    def get(self, ref):
        self.get_calls += 1
        return super().get(ref)


def issue(severity, code="X"):
    return SimpleNamespace(severity=severity, code=code, path="p", message="m")


def make(**kwargs):
    store = kwargs.pop("store", None) or InMemoryDefinitionStore()
    return DefinitionService(store, clock=Clock(), **kwargs), store


def publish_v(service, name="Doc", version=1, **extra):
    """Create (or continue) a workflow up to a published `version`."""
    service.save_draft(body(name, version, **extra))
    return service.publish(DefinitionRef(name, version)).published[0]


def ref(name="Doc", version=1):
    return DefinitionRef(name, version)


# --------------------------------------------------------------------------
class TestStatuses:
    def test_ver_01_statuses_are_draft_published_retired(self):
        assert {s.value for s in Status} == {"draft", "published", "retired"}

    def test_ver_01_a_definition_moves_draft_published_retired(self):
        service, _ = make()
        assert service.save_draft(body()).stored.status is Status.DRAFT
        assert service.publish(ref()).published[0].status is Status.PUBLISHED
        assert service.retire(ref()).status is Status.RETIRED

    def test_ver_01_timestamps_follow_the_lifecycle(self):
        service, _ = make()
        service.save_draft(body())
        service.publish(ref())
        service.retire(ref())
        info = service.list_versions("Doc")[0]
        assert info.created_at < info.published_at < info.retired_at

    def test_ver_01_there_is_no_way_back(self):
        service, _ = make()
        service.save_draft(body())
        with pytest.raises(InvalidStatusTransition):   # a draft cannot be retired
            service.retire(ref())
        service.publish(ref())
        with pytest.raises(InvalidStatusTransition):   # a published version cannot be published again
            service.publish(ref())
        service.retire(ref())
        with pytest.raises(InvalidStatusTransition):   # a retired version cannot be retired again
            service.retire(ref())
        with pytest.raises(InvalidStatusTransition):   # or published
            service.publish(ref())


class TestImmutability:
    def test_ver_02_published_definition_cannot_be_overwritten(self):
        service, _ = make()
        publish_v(service)
        with pytest.raises(DefinitionImmutable):
            service.save_draft(body(sneaky="edit"))
        assert "sneaky" not in service.resolve_for_instance(ref()).body

    def test_ver_02_retired_definition_cannot_be_overwritten(self):
        service, _ = make()
        publish_v(service)
        service.retire(ref())
        with pytest.raises(DefinitionImmutable):
            service.save_draft(body(sneaky="edit"))

    def test_ver_02_a_published_body_is_read_only_for_callers(self):
        service, _ = make()
        publish_v(service)
        resolved = service.resolve_for_instance(ref())
        with pytest.raises(TypeError):
            resolved.body["hacked"] = True
        with pytest.raises(AttributeError):
            resolved.body["states"].append({"name": "X"})   # lists are frozen into tuples

    def test_ver_02_the_callers_dict_is_not_kept_by_reference(self):
        service, _ = make()
        original = body()
        service.save_draft(original)
        service.publish(ref())
        original["states"].append({"name": "Sneaky"})     # changing it afterwards changes nothing
        assert len(service.resolve_for_instance(ref()).body["states"]) == 2

    def test_ver_02_the_error_tells_you_what_to_do(self):
        service, _ = make()
        publish_v(service)
        with pytest.raises(DefinitionImmutable, match="next version as a new draft"):
            service.save_draft(body())

    def test_ver_02_creating_the_next_draft_leaves_the_published_one_untouched(self):
        service, _ = make()
        publish_v(service)
        before = thaw(service.resolve_for_instance(ref()).body)
        service.new_draft("Doc")
        assert thaw(service.resolve_for_instance(ref()).body) == before
        assert service.status_of(ref()) is Status.PUBLISHED


class TestIntegerVersions:
    @pytest.mark.parametrize("bad", [True, "2", 2.0, 0, -1, None])
    def test_ver_03_only_whole_numbers_of_one_or_more_are_versions(self, bad):
        service, _ = make()
        with pytest.raises(InvalidVersion):
            service.save_draft(body(version=bad))

    def test_ver_03_ref_values_are_checked_too(self):
        with pytest.raises(InvalidVersion):
            DefinitionRef("Doc", 0)
        with pytest.raises(InvalidVersion):
            DefinitionRef("Doc", "1")

    @pytest.mark.parametrize("broken", [{}, {"version": 1}, {"name": "Doc"}, {"name": "1bad", "version": 1}])
    def test_ver_03_name_and_version_are_required(self, broken):
        service, _ = make()
        with pytest.raises(InvalidDefinition):
            service.save_draft(broken)

    def test_ver_03_versions_have_no_gaps(self):
        service, _ = make()
        with pytest.raises(InvalidVersion, match="must be 1"):
            service.save_draft(body(version=2))                 # the first version is 1
        publish_v(service, version=1)
        with pytest.raises(InvalidVersion, match="must be 2"):
            service.save_draft(body(version=3))                 # the next one is 2

    def test_ver_03_listed_versions_are_ints_in_order(self):
        service, _ = make()
        publish_v(service, version=1)
        publish_v(service, version=2)
        assert [i.version for i in service.list_versions("Doc")] == [1, 2]
        assert all(type(i.version) is int for i in service.list_versions("Doc"))


class TestNextVersionAsDraft:
    def test_ver_04_a_change_creates_version_n_plus_1_as_a_draft(self):
        service, _ = make()
        publish_v(service, note="original")
        result = service.new_draft("Doc")
        assert result.stored.ref == ref("Doc", 2) and result.stored.status is Status.DRAFT
        assert result.stored.body["version"] == 2
        assert result.stored.body["note"] == "original"        # starts as a copy of v1
        assert service.status_of(ref("Doc", 1)) is Status.PUBLISHED

    def test_ver_04_a_new_draft_can_start_from_a_retired_version(self):
        service, _ = make()
        publish_v(service)
        service.retire(ref())
        assert service.new_draft("Doc").stored.ref == ref("Doc", 2)

    def test_ver_04_a_given_body_is_used_but_name_and_version_are_set_for_you(self):
        service, _ = make()
        publish_v(service)
        result = service.new_draft("Doc", body("Doc", 99, note="fresh"))
        assert result.stored.version == 2 and result.stored.body["note"] == "fresh"

    def test_ver_04_a_body_for_another_workflow_is_refused(self):
        service, _ = make()
        publish_v(service)
        with pytest.raises(InvalidDefinition):
            service.new_draft("Doc", body("Other", 2))

    def test_ver_04_first_version_of_a_new_workflow_is_1(self):
        service, _ = make()
        assert service.new_draft("Fresh", body("Fresh", 7)).stored.ref == ref("Fresh", 1)

    def test_ver_04_unknown_workflow_without_a_body_is_not_found(self):
        service, _ = make()
        with pytest.raises(DefinitionNotFound):
            service.new_draft("Ghost")

    def test_ver_04_only_one_draft_is_open_at_a_time(self):
        service, _ = make()
        publish_v(service)
        service.new_draft("Doc")
        with pytest.raises(DraftAlreadyExists, match="edit that draft"):
            service.new_draft("Doc")
        with pytest.raises(DraftAlreadyExists):
            service.save_draft(body(version=3))

    def test_ver_04_the_service_refuses_a_second_draft_before_asking_the_database(self):
        class SpyStore(InMemoryDefinitionStore):
            inserts = 0

            def insert_draft(self, *args, **kwargs):
                self.inserts += 1
                return super().insert_draft(*args, **kwargs)

        service, store = make(store=SpyStore())
        publish_v(service)
        service.new_draft("Doc")
        inserts = store.inserts
        with pytest.raises(DraftAlreadyExists):
            service.save_draft(body(version=3))
        assert store.inserts == inserts      # an adapter that forgot the rule cannot be trusted alone

    def test_ver_04_the_open_draft_can_be_edited_until_it_is_published(self):
        service, _ = make()
        publish_v(service)
        service.new_draft("Doc")
        service.save_draft(body(version=2, note="edited"))
        assert service.save_draft(body(version=2, note="edited again")).stored.body["note"] == "edited again"
        assert [i.version for i in service.list_versions("Doc")] == [1, 2]   # still just two versions

    def test_ver_04_two_people_creating_the_next_draft_at_once_get_exactly_one(self):
        service, _ = make()
        publish_v(service)
        barrier = threading.Barrier(8)

        def attempt(_):
            barrier.wait()
            try:
                service.new_draft("Doc")
                return "ok"
            except VersionConflict:
                return "conflict"

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(attempt, range(8)))
        assert results.count("ok") == 1 and results.count("conflict") == 7
        assert [i.version for i in service.list_versions("Doc")] == [1, 2]


class TestNewInstancesUseLatestPublished:
    def test_ver_05_new_instances_get_the_latest_published_version(self):
        service, _ = make()
        publish_v(service, version=1)
        assert service.resolve_for_new_instance("Doc").ref == ref("Doc", 1)
        publish_v(service, version=2)
        assert service.resolve_for_new_instance("Doc").ref == ref("Doc", 2)

    def test_ver_05_a_draft_is_never_used_by_new_instances(self):
        service, _ = make()
        publish_v(service)
        service.new_draft("Doc")
        assert service.resolve_for_new_instance("Doc").ref == ref("Doc", 1)

    def test_ver_05_nothing_published_means_no_new_instances(self):
        service, _ = make()
        with pytest.raises(NoPublishedVersion):
            service.resolve_for_new_instance("Doc")
        service.save_draft(body())                       # a draft is not enough
        with pytest.raises(NoPublishedVersion):
            service.resolve_for_new_instance("Doc")

    def test_ver_05_the_loader_builds_what_the_engine_uses(self):
        service, _ = make(loader=lambda b: SimpleNamespace(name=b["name"], states=len(b["states"])))
        publish_v(service)
        assert service.resolve_for_new_instance("Doc").definition.states == 2

    def test_ver_05_workflows_are_independent(self):
        service, _ = make()
        publish_v(service, "One")
        publish_v(service, "Two")
        publish_v(service, "Two", 2)
        assert service.resolve_for_new_instance("One").ref.version == 1
        assert service.resolve_for_new_instance("Two").ref.version == 2


class TestInstancePinning:
    def test_ver_06_an_instance_keeps_its_version_when_a_new_one_is_published(self):
        """TST-04: publish v2 while a v1 instance is mid-flight."""
        service, _ = make()
        publish_v(service, version=1, marker="one")
        pin = service.resolve_for_new_instance("Doc").ref          # an instance starts on v1
        publish_v(service, version=2, marker="two")                # v2 goes live

        assert service.resolve_for_instance(pin).body["marker"] == "one"      # the old instance is unaffected
        assert service.resolve_for_new_instance("Doc").body["marker"] == "two"  # new ones use v2

    def test_ver_06_the_pin_survives_the_version_being_retired(self):
        service, _ = make()
        publish_v(service, version=1)
        pin = service.resolve_for_new_instance("Doc").ref
        publish_v(service, version=2)
        service.retire(pin)
        assert service.resolve_for_instance(pin).ref == pin

    def test_ver_06_many_versions_each_resolve_to_themselves(self):
        service, _ = make()
        for v in (1, 2, 3):
            publish_v(service, version=v, marker=f"m{v}")
        assert [service.resolve_for_instance(ref("Doc", v)).body["marker"] for v in (1, 2, 3)] == ["m1", "m2", "m3"]

    def test_ver_06_an_instance_cannot_be_pinned_to_a_draft(self):
        service, _ = make()
        service.save_draft(body())
        with pytest.raises(DefinitionNotPublished):
            service.resolve_for_instance(ref())

    def test_ver_06_unknown_pin_is_not_found(self):
        service, _ = make()
        with pytest.raises(DefinitionNotFound):
            service.resolve_for_instance(ref("Ghost", 1))

    def test_ver_06_a_ref_is_a_plain_comparable_value(self):
        assert ref("Doc", 2) == DefinitionRef("Doc", 2)
        assert len({ref("Doc", 2), DefinitionRef("Doc", 2), ref("Doc", 3)}) == 2
        assert str(ref("Doc", 2)) == "Doc v2"


class TestRetire:
    def test_ver_07_retired_version_gets_no_new_instances_but_running_ones_continue(self):
        service, _ = make()
        publish_v(service)
        pin = service.resolve_for_new_instance("Doc").ref
        service.retire(pin)
        with pytest.raises(NoPublishedVersion):
            service.resolve_for_new_instance("Doc")
        assert service.resolve_for_instance(pin).ref == pin      # the running instance carries on

    def test_ver_07_retiring_the_newest_version_falls_back_to_an_older_published_one(self):
        """The literal reading of 'latest published'. Use retire_workflow to stop everything."""
        service, _ = make()
        publish_v(service, version=1)
        publish_v(service, version=2)
        service.retire(ref("Doc", 2))
        assert service.resolve_for_new_instance("Doc").ref == ref("Doc", 1)

    def test_ver_07_retire_workflow_stops_new_instances_on_every_version(self):
        service, _ = make()
        publish_v(service, version=1)
        publish_v(service, version=2)
        retired = service.retire_workflow("Doc")
        assert [r.version for r in retired] == [1, 2] and all(r.status is Status.RETIRED for r in retired)
        with pytest.raises(NoPublishedVersion):
            service.resolve_for_new_instance("Doc")
        assert service.resolve_for_instance(ref("Doc", 1)).ref == ref("Doc", 1)   # still running
        assert service.retire_workflow("Doc") == []                               # nothing left to retire

    def test_ver_07_retire_workflow_leaves_an_open_draft_alone(self):
        service, _ = make()
        publish_v(service)
        service.new_draft("Doc")
        service.retire_workflow("Doc")
        assert service.status_of(ref("Doc", 2)) is Status.DRAFT

    def test_ver_07_a_retired_version_can_still_be_read_and_compared(self):
        service, _ = make()
        publish_v(service, version=1)
        publish_v(service, version=2, note="x")
        service.retire(ref("Doc", 1))
        assert service.diff("Doc", 1, 2).other_changes[0].field == "note"

    def test_ver_07_retiring_something_unknown_is_not_found(self):
        service, _ = make()
        with pytest.raises(DefinitionNotFound):
            service.retire(ref("Ghost", 1))


class TestCache:
    def test_ver_08_a_published_definition_is_read_from_the_store_once(self):
        service, store = make(store=CountingStore())
        publish_v(service)
        service.resolve_for_instance(ref())
        calls = store.get_calls
        for _ in range(50):
            service.resolve_for_instance(ref())
        assert store.get_calls == calls                       # 50 more lookups, no database reads
        assert service.cache_hits >= 50

    def test_ver_08_the_same_object_is_served_every_time(self):
        service, _ = make()
        publish_v(service)
        assert service.resolve_for_instance(ref()) is service.resolve_for_instance(ref())

    def test_ver_08_retiring_needs_no_cache_invalidation(self):
        service, store = make(store=CountingStore())
        publish_v(service)
        before = service.resolve_for_instance(ref())
        service.retire(ref())
        calls = store.get_calls
        after = service.resolve_for_instance(ref())
        assert after is before and store.get_calls == calls   # still served from memory, still correct

    def test_ver_08_drafts_are_never_cached(self):
        service, _ = make()
        service.save_draft(body())
        with pytest.raises(DefinitionNotPublished):
            service.resolve_for_instance(ref())
        assert service.cache_size == 0
        service.publish(ref())
        service.resolve_for_instance(ref())
        assert service.cache_size == 1

    def test_ver_08_the_loader_runs_once_per_version_even_with_many_threads(self):
        calls = []
        service, _ = make(loader=lambda b: calls.append(b["version"]) or object())
        publish_v(service)
        barrier = threading.Barrier(16)

        def look(_):
            barrier.wait()
            return service.resolve_for_instance(ref())

        with ThreadPoolExecutor(16) as pool:
            results = list(pool.map(look, range(16)))
        assert calls == [1]
        assert all(r is results[0] for r in results)

    def test_ver_08_each_version_has_its_own_cache_entry(self):
        service, _ = make()
        publish_v(service, version=1)
        publish_v(service, version=2)
        service.resolve_for_instance(ref("Doc", 1))
        service.resolve_for_instance(ref("Doc", 2))
        assert service.cache_size == 2


class TestDiff:
    @staticmethod
    def two_versions(**changes):
        old = body()
        new = {**body(version=2), **changes}
        return old, new

    def test_ver_10_identical_definitions_have_no_diff(self):
        d = diff_definitions(body(), body(version=2))
        assert d.is_empty and d.old_version == 1 and d.new_version == 2
        assert "no changes" in d.summary()

    def test_ver_10_states_added_removed_changed(self):
        old, new = self.two_versions()
        new["states"] = [{"name": "A", "is_start_state": True, "label": "Begin"},
                         {"name": "C", "is_end_state": True}]
        d = diff_definitions(old, new)
        assert d.states_added == ("C",) and d.states_removed == ("B",)
        assert [(c.key, [(f.field, f.old, f.new) for f in c.changes]) for c in d.states_changed] == [
            ("A", [("label", None, "Begin")])]

    def test_ver_10_transitions_added_removed_changed(self):
        old, new = self.two_versions()
        new["transitions"] = [
            {"from": "A", "targets": ["C"], "udf": "go_v2", "trigger": "manual",
             "action": "go", "allowedRoles": ["r"]},                       # same action, new udf and target
            {"from": "A", "targets": ["B"], "udf": "later", "trigger": "timer", "after": "P1D"},
        ]
        d = diff_definitions(old, new)
        assert d.transitions_added == ("A [timer]",)
        assert d.transitions_removed == ()
        [change] = d.transitions_changed
        assert change.key == "A [manual:go]"
        assert {c.field: (c.old, c.new) for c in change.changes} == {
            "targets": (["B"], ["C"]), "udf": ("go", "go_v2")}

    def test_ver_10_removed_transition_is_reported(self):
        old, new = self.two_versions(transitions=[])
        assert diff_definitions(old, new).transitions_removed == ("A [manual:go]",)

    def test_ver_10_from_list_is_compared_per_source_state(self):
        old = body()
        old["transitions"] = [{"from": ["A", "B"], "targets": ["C"], "udf": "u",
                               "trigger": "manual", "action": "x", "allowedRoles": ["r"]}]
        new = body(version=2)
        new["transitions"] = [{"from": ["A"], "targets": ["C"], "udf": "u",
                               "trigger": "manual", "action": "x", "allowedRoles": ["r"]}]
        assert diff_definitions(old, new).transitions_removed == ("B [manual:x]",)

    def test_ver_10_respelling_a_key_or_reordering_a_set_is_not_a_change(self):
        old = body()
        new = body(version=2)
        new["transitions"] = [{"from": "A", "targets": ["B"], "udf": "go", "trigger": "manual",
                               "action": "go", "allowed_roles": ["r"]}]        # snake_case
        new["states"] = [{"name": "A", "isStartState": True}, {"name": "B", "isEndState": True}]  # camelCase
        assert diff_definitions(old, new).is_empty
        old["transitions"][0]["allowedRoles"] = ["a", "b"]
        new["transitions"][0]["allowed_roles"] = ["b", "a"]
        assert diff_definitions(old, new).is_empty

    def test_ver_10_changed_roles_are_a_change(self):
        old, new = self.two_versions()
        new["transitions"][0]["allowedRoles"] = ["r", "boss"]
        [change] = diff_definitions(old, new).transitions_changed
        assert change.changes[0].field == "allowedRoles"

    def test_ver_10_relations_are_compared(self):
        old = body(relations={"audit": "AuditCheck"})
        new = body(version=2, relations={"audit": "AuditCheck2", "review": "Review"})
        d = diff_definitions(old, new)
        assert d.relations_added == ("review",)
        assert [(c.field, c.old, c.new) for c in d.relations_changed] == [("audit", "AuditCheck", "AuditCheck2")]

    def test_ver_10_relations_given_as_a_list_work_too(self):
        d = diff_definitions(body(relations=["a"]), body(version=2, relations=["a", "b"]))
        assert d.relations_added == ("b",) and d.relations_removed == ()

    def test_ver_10_other_top_level_fields_are_reported_and_the_version_is_not(self):
        d = diff_definitions(body(title="Old"), body(version=2, title="New"))
        assert [(c.field, c.old, c.new) for c in d.other_changes] == [("title", "Old", "New")]

    def test_ver_10_summary_is_readable(self):
        old, new = self.two_versions()
        new["states"].append({"name": "C", "is_end_state": True})
        new["transitions"][0]["udf"] = "go_v2"
        text = diff_definitions(old, new).summary()
        assert "v1 -> v2" in text and "+ state added: C" in text
        assert "~ transition changed: A [manual:go]" in text and "'go' -> 'go_v2'" in text

    def test_ver_10_service_diff_compares_stored_versions(self):
        service, _ = make()
        publish_v(service, version=1)
        service.new_draft("Doc")
        service.save_draft({**thaw(service.list_versions("Doc") and service._store.get(ref("Doc", 2)).body),
                            "note": "changed"})
        d = service.diff("Doc", 1, 2)
        assert d.old_version == 1 and d.new_version == 2
        assert [c.field for c in d.other_changes] == ["note"]

    def test_ver_10_service_diff_of_an_unknown_version_is_not_found(self):
        service, _ = make()
        publish_v(service)
        with pytest.raises(DefinitionNotFound):
            service.diff("Doc", 1, 2)


class TestPublishGate:
    """VAL-20 wiring: save reports, publish blocks."""

    def test_val_20_save_reports_findings_but_never_blocks(self):
        service, _ = make(gate=lambda b, others: [issue("error", "BAD"), issue("warning", "MEH")])
        result = service.save_draft(body())
        assert [i.code for i in result.issues] == ["BAD", "MEH"]
        assert result.stored.status is Status.DRAFT

    def test_val_20_publish_with_errors_is_blocked_and_changes_nothing(self):
        service, _ = make(gate=lambda b, others: [issue("error", "BAD")])
        service.save_draft(body())
        with pytest.raises(PublishBlocked, match="BAD") as info:
            service.publish(ref())
        assert [e.code for e in info.value.errors] == ["BAD"]
        assert service.status_of(ref()) is Status.DRAFT

    def test_val_20_warnings_do_not_block_and_are_returned(self):
        service, _ = make(gate=lambda b, others: [issue("warning", "MEH")])
        service.save_draft(body())
        result = service.publish(ref())
        assert [w.code for w in result.warnings] == ["MEH"]
        assert service.status_of(ref()) is Status.PUBLISHED

    def test_val_14_the_gate_sees_published_workflows_but_not_the_candidate_itself(self):
        seen = {}

        def gate(candidate, others):
            seen["candidate"], seen["others"] = candidate["name"], sorted(others)
            return []

        service, _ = make(gate=gate)
        publish_v(service, "Child")
        service.save_draft(body("Parent"))
        service.publish(ref("Parent", 1))
        assert seen == {"candidate": "Parent", "others": ["Child"]}

    def test_val_14_retired_only_workflows_are_not_offered_as_relation_targets(self):
        seen = {}
        service, _ = make(gate=lambda c, others: seen.update(others=sorted(others)) or [])
        publish_v(service, "Old")
        service.retire_workflow("Old")
        service.save_draft(body("New"))
        service.publish(ref("New", 1))
        assert seen["others"] == []

    def test_val_14_a_batch_publishes_together_and_members_see_each_other(self):
        seen = {}

        def gate(candidate, others):
            seen[candidate["name"]] = sorted(others)
            return []

        service, _ = make(gate=gate)
        for n in ("Requisition", "Application", "InterviewRound"):
            service.save_draft(body(n))
        result = service.publish(ref("Requisition"), ref("Application"), ref("InterviewRound"))
        assert len(result.published) == 3
        assert seen["Requisition"] == ["Application", "InterviewRound"]
        assert all(service.status_of(ref(n)) is Status.PUBLISHED for n in seen)

    def test_val_14_one_bad_member_blocks_the_whole_batch(self):
        service, _ = make(gate=lambda c, o: [issue("error", "BAD")] if c["name"] == "Bad" else [])
        service.save_draft(body("Good"))
        service.save_draft(body("Bad"))
        with pytest.raises(PublishBlocked):
            service.publish(ref("Good"), ref("Bad"))
        assert service.status_of(ref("Good")) is Status.DRAFT      # nothing was published

    def test_a_batch_cannot_hold_two_versions_of_one_workflow(self):
        service, _ = make()
        publish_v(service)
        service.new_draft("Doc")
        with pytest.raises(InvalidStatusTransition):
            service.publish(ref("Doc", 1), ref("Doc", 2))

    def test_only_drafts_can_be_published_and_they_must_exist(self):
        service, _ = make()
        with pytest.raises(DefinitionNotFound):
            service.publish(ref("Ghost"))
        publish_v(service)
        with pytest.raises(InvalidStatusTransition, match="only a draft"):
            service.publish(ref())
        with pytest.raises(ValueError):
            service.publish()

    def test_publishing_the_same_draft_twice_at_once_succeeds_exactly_once(self):
        service, _ = make()
        service.save_draft(body())
        barrier = threading.Barrier(8)

        def attempt(_):
            barrier.wait()
            try:
                service.publish(ref())
                return "ok"
            except (StatusConflict, InvalidStatusTransition):
                return "lost"

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(attempt, range(8)))
        assert results.count("ok") == 1 and results.count("lost") == 7
