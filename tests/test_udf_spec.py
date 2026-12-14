"""Section 3 of tasks.md: UDF registry and contract (UDF-01 to UDF-10).

Every test is named after the requirement it proves.
"""

import importlib.util
from types import SimpleNamespace

import pytest

from workflow_engine.udf import (
    EngineHandle,
    InvalidTargetError,
    MissingUdfError,
    Reject,
    TransitionRejected,
    UdfCall,
    UdfContractError,
    UdfNotFound,
    UdfRegistrationError,
    UdfRegistry,
    UndeclaredRelationError,
    build_manifest,
    check_manifest,
    default_registry,
    deprecated_udf_references,
    diff_manifests,
    execute_udf,
    load_manifest,
    register_udf,
    save_manifest,
    udf_usage_report,
    verify_live_udfs,
)
from workflow_engine.udf.audit import find_forbidden_imports
from workflow_engine.udf.testing import InMemoryBackend


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def make_call(**overrides) -> UdfCall:
    base = dict(
        instance_id="inst-1",
        workflow="DocumentApproval",
        workflow_version=2,
        from_state="Review",
        state_entry="2026-01-01T10:00:00Z",
        udf_name="decide",
        targets=("Approved", "Rejected"),
        actor="priya",
        roles=frozenset({"reviewer"}),
        relations=frozenset({"audit"}),
    )
    base.update(overrides)
    return UdfCall(**base)


def run(func, *, ctx=None, backend=None, **call_overrides):
    """Register `func` as 'decide' and execute it."""
    registry = UdfRegistry()
    registry.add("decide", func)
    return execute_udf(registry, make_call(**call_overrides), ctx or {}, backend or InMemoryBackend())


def defn(name, version, *udfs):
    return SimpleNamespace(name=name, version=version,
                           transitions=[SimpleNamespace(udf=u) for u in udfs])


class FakeSource:
    """Stands in for the persistence layer."""

    def __init__(self, definitions, counts):
        self._defs = {(d.name, d.version): d for d in definitions}
        self._counts = counts

    def live_instance_counts(self):
        return self._counts

    def get_definition(self, name, version):
        return self._defs[(name, version)]


def _approve(ctx, engine):
    return "Approved"


# --------------------------------------------------------------------------
class TestUdfRegistry:
    def test_udf_01_registered_by_name_with_a_decorator(self):
        registry = UdfRegistry()

        @registry.register("approve_small")
        def approve_small(ctx, engine):
            return "Approved"

        assert "approve_small" in registry
        assert registry.get("approve_small").func is approve_small
        # the decorator hands the function back untouched, so it is unit-testable
        assert approve_small({}, None) == "Approved"

    def test_udf_01_names_are_unique(self):
        registry = UdfRegistry()
        registry.add("x", _approve)
        with pytest.raises(UdfRegistrationError, match="already registered"):
            registry.add("x", _approve)

    @pytest.mark.parametrize("bad", ["", "1abc", "has space", "dot.name", "über", None])
    def test_udf_01_invalid_names_rejected(self, bad):
        with pytest.raises(UdfRegistrationError, match="invalid UDF name"):
            UdfRegistry().add(bad, _approve)

    def test_udf_01_unknown_name_raises_not_found(self):
        with pytest.raises(UdfNotFound):
            UdfRegistry().get("nope")

    def test_udf_01_registry_can_be_listed(self):
        registry = UdfRegistry()
        registry.add("b", _approve)
        registry.add("a", _approve)
        assert [i.name for i in registry] == ["a", "b"]
        assert registry.names() == frozenset({"a", "b"})
        assert registry.udfs == frozenset({"a", "b"})  # what the publish validator reads
        assert len(registry) == 2

    def test_udf_01_default_registry_decorator(self):
        @register_udf("default_registry_probe")
        def probe(ctx, engine):
            return "Approved"

        assert "default_registry_probe" in default_registry


class TestUdfSignature:
    def test_udf_02_signature_is_ctx_engine_returning_target(self):
        seen = {}

        def decide(ctx, engine):
            seen["ctx"], seen["engine"] = ctx, engine
            return "Rejected"

        outcome = run(decide, ctx={"amount": 5})
        assert outcome.target == "Rejected"
        assert seen["ctx"] == {"amount": 5} and type(seen["ctx"]) is dict
        assert isinstance(seen["engine"], EngineHandle)

    @pytest.mark.parametrize(
        "bad",
        [
            lambda ctx: "A",                        # too few
            lambda ctx, engine, extra: "A",         # too many (required)
            lambda *, ctx, engine: "A",             # keyword-only
            lambda: "A",
        ],
    )
    def test_udf_02_wrong_signature_rejected_at_registration(self, bad):
        with pytest.raises(UdfRegistrationError, match=r"\(ctx, engine\)"):
            UdfRegistry().add("bad", bad)

    def test_udf_02_flexible_but_compatible_signatures_allowed(self):
        registry = UdfRegistry()
        registry.add("with_default", lambda ctx, engine, extra=None: "A")
        registry.add("varargs", lambda *args: "A")

    def test_udf_02_async_udfs_rejected(self):
        async def decide(ctx, engine):
            return "A"

        with pytest.raises(UdfRegistrationError, match="async"):
            UdfRegistry().add("decide", decide)


class TestUdfFailureLeavesStateUnchanged:
    def test_udf_03_exception_rejects_the_transition(self):
        def decide(ctx, engine):
            raise ValueError("amount too high")

        with pytest.raises(TransitionRejected) as info:
            run(decide)
        assert info.value.udf == "decide"
        assert isinstance(info.value.cause, ValueError)
        assert "amount too high" in str(info.value)

    def test_udf_03_original_ctx_is_never_touched(self):
        original = {"amount": 5, "tags": ["a"]}

        def decide(ctx, engine):
            ctx["amount"] = 999
            ctx["tags"].append("changed")
            raise RuntimeError("boom after mutating")

        with pytest.raises(TransitionRejected):
            run(decide, ctx=original)
        assert original == {"amount": 5, "tags": ["a"]}

    def test_udf_03_success_returns_new_ctx_without_touching_the_original(self):
        original = {"amount": 5}

        def decide(ctx, engine):
            ctx["reviewed_by"] = engine.actor
            return "Approved"

        outcome = run(decide, ctx=original)
        assert outcome.ctx == {"amount": 5, "reviewed_by": "priya"}
        assert original == {"amount": 5}  # the caller decides when to commit

    def test_udf_03_reject_helper_gives_a_clean_reason(self):
        def decide(ctx, engine):
            raise Reject("needs a second reviewer")

        with pytest.raises(Reject) as info:
            run(decide)
        assert str(info.value) == "needs a second reviewer"
        assert info.value.udf == "decide"

    def test_udf_03_unregistered_udf_raises_not_found(self):
        with pytest.raises(UdfNotFound):
            execute_udf(UdfRegistry(), make_call(), {}, InMemoryBackend())

    def test_udf_03_effects_are_dropped_when_the_udf_fails(self):
        backend = InMemoryBackend()

        def decide(ctx, engine):
            engine.enqueue_effect("email", {"to": "a@b.c"})
            raise RuntimeError("fails after enqueueing")

        with pytest.raises(TransitionRejected):
            run(decide, backend=backend)  # nothing comes back to commit


class TestReturnedTargetIsChecked:
    def test_udf_04_target_inside_the_transitions_targets_is_accepted(self):
        assert run(lambda c, e: "Approved").target == "Approved"

    def test_udf_04_target_outside_the_list_is_rejected(self):
        with pytest.raises(InvalidTargetError, match="not one of the transition's targets"):
            run(lambda c, e: "Archived")

    def test_udf_04_non_string_result_is_rejected(self):
        with pytest.raises(UdfContractError, match="must return a target state name"):
            run(lambda c, e: None)

    def test_udf_04_invalid_target_is_also_a_rejected_transition(self):
        with pytest.raises(TransitionRejected):
            run(lambda c, e: "Archived")

    def test_udf_04_ctx_must_stay_json_serialisable(self):
        def decide(ctx, engine):
            ctx["bad"] = object()
            return "Approved"

        with pytest.raises(UdfContractError, match="JSON"):
            run(decide)


class TestNarrowEngineHandle:
    PUBLIC = {"actor", "roles", "create_child", "children", "fire_child",
              "cancel_children", "aggregate", "idempotency_key", "enqueue_effect"}

    def test_udf_05_handle_exposes_only_the_narrow_surface(self):
        handle = EngineHandle(make_call(), InMemoryBackend())
        assert {n for n in dir(handle) if not n.startswith("_")} == self.PUBLIC

    def test_udf_05_current_actor_and_roles(self):
        seen = {}

        def decide(ctx, engine):
            seen["actor"], seen["roles"] = engine.actor, engine.roles
            return "Approved"

        run(decide)
        assert seen == {"actor": "priya", "roles": frozenset({"reviewer"})}

    def test_udf_05_create_child_and_children(self):
        backend = InMemoryBackend(relation_workflows={"audit": "AuditCheck"})
        seen = {}

        def decide(ctx, engine):
            child = engine.create_child("audit", {"doc": 7}, start_state="Requested")
            seen["child"] = child
            seen["listed"] = engine.children("audit")
            return "Approved"

        run(decide, backend=backend)
        assert seen["child"].workflow == "AuditCheck" and seen["child"].state == "Requested"
        assert seen["listed"] == [seen["child"]]
        assert backend.created == [("inst-1", "audit", {"doc": 7}, "Requested")]

    def test_udf_05_fire_child_acts_as_the_current_actor(self):
        backend = InMemoryBackend()
        backend.add_child("inst-1", "audit", id="c1", state="Open")

        def decide(ctx, engine):
            engine.fire_child("c1", "cancel")
            return "Approved"

        run(decide, backend=backend)
        assert backend.fired == [("c1", "cancel", "priya", frozenset({"reviewer"}))]

    def test_udf_05_aggregate_gives_counts_by_state_and_outcome(self):
        backend = InMemoryBackend()
        backend.add_child("inst-1", "audit", id="a", state="Done", outcome="pass", is_terminal=True)
        backend.add_child("inst-1", "audit", id="b", state="Done", outcome="pass", is_terminal=True)
        backend.add_child("inst-1", "audit", id="c", state="Done", outcome="fail", is_terminal=True)
        backend.add_child("inst-1", "audit", id="d", state="Open")
        seen = {}

        def decide(ctx, engine):
            seen["agg"] = engine.aggregate("audit")
            return "Approved"

        run(decide, backend=backend)
        agg = seen["agg"]
        assert agg.total == 4 and agg.terminal == 3 and agg.active == 1
        assert agg.by_state == {"Done": 3, "Open": 1}
        assert agg.outcome_count("pass") == 2 and agg.outcome_count("fail") == 1
        assert agg.outcome_count("nobody") == 0

    def test_udf_05_only_declared_relations_can_be_used(self):
        def decide(ctx, engine):
            engine.create_child("undeclared")
            return "Approved"

        with pytest.raises(UndeclaredRelationError, match="undeclared"):
            run(decide)

    def test_udf_05_handle_is_dead_after_the_udf_returns(self):
        stash = []

        def decide(ctx, engine):
            stash.append(engine)
            return "Approved"

        run(decide)
        with pytest.raises(UdfContractError, match="only be used while the UDF is running"):
            stash[0].aggregate("audit")


class TestNoDatabaseAccess:
    def test_udf_06_a_udf_is_given_no_connection(self):
        seen = {}

        def decide(ctx, engine):
            seen["ctx_type"] = type(ctx)
            seen["public"] = {n for n in dir(engine) if not n.startswith("_")}
            return "Approved"

        run(decide)
        assert seen["ctx_type"] is dict
        assert not {"session", "connection", "cursor", "db", "backend"} & seen["public"]

    def test_udf_06_module_importing_a_database_library_cannot_register(self, tmp_path):
        path = tmp_path / "db_udfs.py"
        path.write_text(
            "import sqlite3\n\n\ndef decide(ctx, engine):\n    return 'Approved'\n"
        )
        spec = importlib.util.spec_from_file_location("db_udfs", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        with pytest.raises(UdfRegistrationError, match="sqlite3"):
            UdfRegistry().add("decide", module.decide)

    def test_udf_06_the_check_can_be_switched_off(self, tmp_path):
        path = tmp_path / "db_udfs2.py"
        path.write_text("import sqlite3\n\n\ndef decide(ctx, engine):\n    return 'A'\n")
        spec = importlib.util.spec_from_file_location("db_udfs2", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        UdfRegistry(forbidden_imports=()).add("decide", module.decide)

    @pytest.mark.parametrize(
        "source, expected",
        [
            ("import sqlite3", 1),
            ("import sqlite3.dbapi2", 1),
            ("from sqlalchemy.orm import Session", 1),
            ("from django import db", 1),
            ("import psycopg2, os", 1),
            ("import sqlite3_helpers", 0),        # not the same library
            ("from mysql_like import x", 0),
            ("import json, os", 0),
            ("x = 'import sqlite3'", 0),           # a string is not an import
        ],
    )
    def test_udf_06_import_scanner(self, source, expected):
        from workflow_engine.udf.audit import DEFAULT_FORBIDDEN_IMPORTS

        assert len(find_forbidden_imports(source, DEFAULT_FORBIDDEN_IMPORTS)) == expected


# --------------------------------------------------------------------------
def _v1(ctx, engine):
    return "Approved"


def _v2(ctx, engine):
    return "Rejected"


def _v3(ctx, engine, extra=None):
    return "Approved"


class TestBackwardCompatibility:
    @staticmethod
    def manifest_for(func, name="decide", **kw):
        registry = UdfRegistry()
        registry.add(name, func, **kw)
        return build_manifest(registry)

    def test_udf_07_unchanged_udf_gives_no_changes(self):
        assert diff_manifests(self.manifest_for(_v1), self.manifest_for(_v1)) == []

    def test_udf_07_removing_a_udf_blocks(self):
        changes = diff_manifests(self.manifest_for(_v1), {"udfs": {}})
        assert [(c.kind, c.udf, c.blocking) for c in changes] == [("removed", "decide", True)]
        assert "new name" in changes[0].message

    def test_udf_07_changing_the_signature_blocks(self):
        changes = diff_manifests(self.manifest_for(_v1), self.manifest_for(_v3))
        assert [(c.kind, c.blocking) for c in changes] == [("params_changed", True)]

    def test_udf_07_changing_the_code_asks_for_review_but_does_not_block(self):
        changes = diff_manifests(self.manifest_for(_v1), self.manifest_for(_v2))
        assert [(c.kind, c.blocking) for c in changes] == [("code_changed", False)]

    def test_udf_07_a_new_name_is_just_information(self):
        old = self.manifest_for(_v1, "decide")
        registry = UdfRegistry()
        registry.add("decide", _v1)
        registry.add("decide_v2", _v2)
        changes = diff_manifests(old, build_manifest(registry))
        assert [(c.kind, c.udf, c.blocking) for c in changes] == [("added", "decide_v2", False)]

    def test_udf_07_manifest_round_trips_through_a_file(self, tmp_path):
        registry = UdfRegistry()
        registry.add("decide", _v1)
        path = tmp_path / "udf-manifest.json"
        save_manifest(registry, path)
        assert load_manifest(path) == build_manifest(registry)
        assert check_manifest(registry, path) == []
        registry.add("another", _v2)
        assert [c.kind for c in check_manifest(registry, path)] == ["added"]

    def test_udf_07_missing_manifest_file_counts_as_empty(self, tmp_path):
        registry = UdfRegistry()
        registry.add("decide", _v1)
        assert [c.kind for c in check_manifest(registry, tmp_path / "none.json")] == ["added"]

    def test_udf_07_deprecated_udfs_are_flagged_for_new_definitions(self):
        registry = UdfRegistry()
        registry.add("decide", _v1, replaced_by="decide_v2")
        registry.add("decide_v2", _v2)
        d = defn("DocumentApproval", 3, "decide_v2", "decide", "other_udf")
        assert deprecated_udf_references(d, registry) == [(1, "decide", "decide_v2")]


class TestLiveInstanceReports:
    @pytest.fixture
    def source(self):
        defs = [
            defn("DocumentApproval", 1, "validate", "decide_old"),
            defn("DocumentApproval", 2, "validate", "decide"),
            defn("Requisition", 1, "open_roles"),
            defn("Retired", 1, "legacy_only"),
        ]
        counts = {
            ("DocumentApproval", 1): 3,
            ("DocumentApproval", 2): 10,
            ("Requisition", 1): 4,
            ("Retired", 1): 0,        # no live instances: must be ignored
        }
        return FakeSource(defs, counts)

    @staticmethod
    def registry(*names):
        registry = UdfRegistry()
        for n in names:
            registry.add(n, _approve)
        return registry

    def test_udf_08_report_lists_udfs_used_by_versions_with_live_instances(self, source):
        report = udf_usage_report(self.registry("validate", "decide", "decide_old", "open_roles"), source)
        by_name = {u.udf: u for u in report}

        assert sorted(by_name) == ["decide", "decide_old", "open_roles", "validate"]
        assert "legacy_only" not in by_name  # its only definition has 0 live instances
        assert by_name["validate"].total_instances == 13  # 3 on v1 + 10 on v2
        assert [(r.workflow, r.version, r.instances) for r in by_name["validate"].references] == [
            ("DocumentApproval", 1, 3), ("DocumentApproval", 2, 10),
        ]
        assert by_name["decide_old"].total_instances == 3  # only v1 still needs it
        assert [u.udf for u in report] == sorted(by_name)

    def test_udf_08_report_marks_which_udfs_are_not_registered(self, source):
        report = udf_usage_report(self.registry("validate", "decide"), source)
        missing = {u.udf for u in report if not u.registered}
        assert missing == {"decide_old", "open_roles"}

    def test_udf_08_also_check_adds_latest_published_definitions_with_zero_instances(self, source):
        latest = defn("Brand", 1, "brand_new")
        report = udf_usage_report(self.registry("validate"), source, also_check=[latest])
        usage = {u.udf: u for u in report}
        assert usage["brand_new"].total_instances == 0
        assert usage["brand_new"].references[0].workflow == "Brand"

    def test_udf_09_startup_fails_when_a_live_udf_is_missing(self, source):
        with pytest.raises(MissingUdfError) as info:
            verify_live_udfs(self.registry("validate", "decide"), source)
        message = str(info.value)
        assert "decide_old" in message and "DocumentApproval v1 (3 live instances)" in message
        assert "open_roles" in message and "Requisition v1 (4 live instances)" in message
        assert {u.udf for u in info.value.missing} == {"decide_old", "open_roles"}

    def test_udf_09_startup_passes_when_everything_live_is_registered(self, source):
        report = verify_live_udfs(
            self.registry("validate", "decide", "decide_old", "open_roles"), source
        )
        assert len(report) == 4

    def test_udf_09_a_missing_udf_with_no_live_instances_does_not_fail_startup(self, source):
        # 'legacy_only' belongs to a version with 0 live instances
        verify_live_udfs(self.registry("validate", "decide", "decide_old", "open_roles"), source)

    def test_udf_09_latest_published_versions_can_be_included(self, source):
        latest = defn("Brand", 1, "brand_new")
        with pytest.raises(MissingUdfError, match="brand_new"):
            verify_live_udfs(
                self.registry("validate", "decide", "decide_old", "open_roles"),
                source,
                also_check=[latest],
            )


class TestSideEffects:
    def test_udf_10_idempotency_key_is_stable_across_retries_of_the_same_attempt(self):
        keys = []

        def decide(ctx, engine):
            keys.append(engine.idempotency_key("charge"))
            return "Approved"

        run(decide)
        run(decide)  # a retry of the same transition attempt
        assert keys[0] == keys[1]

    @pytest.mark.parametrize(
        "change",
        [
            dict(state_entry="2026-01-02T09:00:00Z"),  # the state was entered again (e.g. escalation)
            dict(instance_id="inst-2"),
            dict(workflow_version=3),
            dict(from_state="Draft"),
        ],
    )
    def test_udf_10_idempotency_key_changes_when_the_situation_changes(self, change):
        def key_of(**overrides):
            seen = []

            def decide(ctx, engine):
                seen.append(engine.idempotency_key("charge"))
                return "Approved"

            run(decide, **overrides)
            return seen[0]

        assert key_of() != key_of(**change)

    def test_udf_10_key_depends_on_purpose(self):
        seen = {}

        def decide(ctx, engine):
            seen["a"], seen["b"] = engine.idempotency_key("a"), engine.idempotency_key("b")
            return "Approved"

        run(decide)
        assert seen["a"] != seen["b"]

    def test_udf_10_outbox_effects_come_back_with_the_outcome(self):
        def decide(ctx, engine):
            engine.enqueue_effect("email", {"to": "a@b.c", "subject": "Approved"})
            engine.enqueue_effect("webhook", {"url": "https://example.test/hook"})
            return "Approved"

        outcome = run(decide)
        assert [(e.kind, dict(e.payload)) for e in outcome.effects] == [
            ("email", {"to": "a@b.c", "subject": "Approved"}),
            ("webhook", {"url": "https://example.test/hook"}),
        ]
        assert all(len(e.key) == 32 for e in outcome.effects)

    def test_udf_10_the_same_effect_enqueued_twice_is_kept_once(self):
        def decide(ctx, engine):
            engine.enqueue_effect("email", {"to": "a@b.c"})
            engine.enqueue_effect("email", {"to": "a@b.c"})
            engine.enqueue_effect("email", {"to": "other@b.c"})
            return "Approved"

        assert len(run(decide).effects) == 2

    def test_udf_10_effect_keys_are_stable_between_attempts(self):
        def decide(ctx, engine):
            engine.enqueue_effect("email", {"to": "a@b.c"})
            return "Approved"

        assert run(decide).effects[0].key == run(decide).effects[0].key

    def test_udf_10_effect_payload_must_be_json(self):
        def decide(ctx, engine):
            engine.enqueue_effect("email", {"when": object()})
            return "Approved"

        with pytest.raises(UdfContractError, match="JSON"):
            run(decide)

    def test_udf_10_effect_payload_is_copied(self):
        payload = {"to": ["a@b.c"]}

        def decide(ctx, engine):
            engine.enqueue_effect("email", payload)
            payload["to"].append("late@b.c")  # changing it afterwards changes nothing
            return "Approved"

        assert dict(run(decide).effects[0].payload) == {"to": ["a@b.c"]}
