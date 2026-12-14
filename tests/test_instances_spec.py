"""Section 5 of tasks.md: instances (INS-01 to INS-07).

These tests wire the real building blocks together, the way production would:
schema.load_definition -> versioning.DefinitionService -> instances.InstanceService
over an InMemoryInstanceStore. No fakes except the clock and id factory.
"""

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.instances import (
    CtxNotSerializable,
    CtxTooLarge,
    InMemoryInstanceStore,
    InstanceNotFound,
    InstanceService,
    InvalidInstance,
    InvalidRelation,
    InvalidStartState,
    TerminalInstanceState,
    normalize_ctx,
    thaw,
)
from workflow_engine.schema import load_definition
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore

# --------------------------------------------------------------------------
# a real definition resolver: schema + versioning wired together
# --------------------------------------------------------------------------
DOC = {
    "name": "Doc",
    "version": 1,
    "relations": {"audit": "Audit"},
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Approved", "is_end_state": True, "outcome": "approved"},
        {"name": "Rejected", "is_end_state": True, "outcome": "rejected"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "submit", "trigger": "manual",
         "action": "submit", "allowedRoles": ["author"]},
        {"from": ["Review"], "targets": ["Approved"], "udf": "approve", "trigger": "manual",
         "action": "approve", "allowedRoles": ["reviewer"]},
        {"from": ["Review"], "targets": ["Rejected"], "udf": "reject", "trigger": "manual",
         "action": "reject", "allowedRoles": ["reviewer"]},
    ],
}

TWO_STARTS = {
    "name": "TwoStarts",
    "version": 1,
    "states": [
        {"name": "Web", "is_start_state": True},
        {"name": "Import", "is_start_state": True},
        {"name": "Done", "is_end_state": True, "outcome": "done"},
    ],
    "transitions": [
        {"from": ["Web", "Import"], "targets": ["Done"], "udf": "finish",
         "trigger": "manual", "action": "finish", "allowedRoles": ["system"]},
    ],
}

AUDIT = {
    "name": "Audit",
    "version": 1,
    "states": [
        {"name": "Pending", "is_start_state": True},
        {"name": "Passed", "is_end_state": True, "outcome": "passed"},
    ],
    "transitions": [
        {"from": ["Pending"], "targets": ["Passed"], "udf": "check",
         "trigger": "manual", "action": "check", "allowedRoles": ["auditor"]},
    ],
}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(minutes=1)
        return self.now


class Counter:
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1
        return f"i-{self.n}"


def build(*bodies):
    """Publish the given definitions and return an InstanceService over them."""
    store = InMemoryInstanceStore()
    default_store = InMemoryDefinitionStore()
    clock = Clock()
    defs = DefinitionService(default_store, clock=clock, loader=load_definition)
    for body in bodies:
        defs.save_draft(body)
        defs.publish(DefinitionRef(body["name"], body["version"]))
    return InstanceService(store, defs, clock=clock, id_factory=Counter()), defs, store


@pytest.fixture
def svc():
    service, _, _ = build(DOC, TWO_STARTS, AUDIT)
    return service


# --------------------------------------------------------------------------
class TestCreateInstance:
    def test_ins_01_create_with_initial_ctx_and_no_parent(self, svc):
        created = svc.create_instance("Doc", ctx={"amount": 100})
        inst = created.instance
        assert inst.id == "i-1" and inst.is_root
        assert inst.workflow == "Doc" and inst.workflow_version == 1
        assert inst.state == "Draft"
        assert thaw(inst.ctx) == {"amount": 100}
        assert inst.parent_id is None and inst.relation is None
        assert svc.get_instance("i-1") == inst

    def test_ins_01_ctx_defaults_to_an_empty_object(self, svc):
        assert thaw(svc.create_instance("Doc").instance.ctx) == {}

    def test_ins_01_creating_a_child_under_a_parent_and_relation(self, svc):
        parent = svc.create_instance("Doc").instance
        child = svc.create_instance("Audit", parent_id=parent.id, relation="audit").instance
        assert child.parent_id == parent.id and child.relation == "audit"
        assert [c.id for c in svc.get_children(parent.id)] == [child.id]

    def test_ins_01_a_parent_without_a_relation_is_refused(self, svc):
        parent = svc.create_instance("Doc").instance
        with pytest.raises(InvalidRelation):
            svc.create_instance("Audit", parent_id=parent.id)

    def test_ins_01_a_relation_without_a_parent_is_refused(self, svc):
        with pytest.raises(InvalidRelation):
            svc.create_instance("Audit", relation="audit")

    def test_ins_01_a_relation_the_workflow_does_not_declare_is_refused(self, svc):
        parent = svc.create_instance("Doc").instance
        with pytest.raises(InvalidRelation, match="does not declare"):
            svc.create_instance("Audit", parent_id=parent.id, relation="not_declared")

    def test_ins_01_an_unknown_parent_is_not_found(self, svc):
        with pytest.raises(InstanceNotFound):
            svc.create_instance("Audit", parent_id="ghost", relation="audit")

    def test_ins_01_the_creation_row_is_the_first_history_entry(self, svc):
        created = svc.create_instance("Doc", ctx={"a": 1})
        history = svc.get_history(created.instance.id)
        assert len(history) == 1
        assert history[0].from_state is None and history[0].to_state == "Draft"
        assert history[0].trigger == "create"
        assert thaw(history[0].ctx) == {"a": 1}

    def test_ins_01_the_caller_supplied_id_is_used(self, svc):
        created = svc.create_instance("Doc", instance_id="custom-id")
        assert created.instance.id == "custom-id"
        assert svc.get_instance("custom-id").id == "custom-id"


class TestStartState:
    def test_ins_02_a_single_start_state_needs_no_parameter(self, svc):
        assert svc.create_instance("Doc").instance.state == "Draft"

    def test_ins_02_several_start_states_require_the_parameter(self, svc):
        with pytest.raises(InvalidStartState, match="pass start_state"):
            svc.create_instance("TwoStarts")

    def test_ins_02_the_parameter_selects_one_of_the_start_states(self, svc):
        assert svc.create_instance("TwoStarts", start_state="Web").instance.state == "Web"
        assert svc.create_instance("TwoStarts", start_state="Import").instance.state == "Import"

    def test_ins_02_a_state_that_is_not_a_start_state_is_refused(self, svc):
        with pytest.raises(InvalidStartState, match="not a start state"):
            svc.create_instance("TwoStarts", start_state="Done")

    def test_ins_02_a_definition_without_a_start_state_cannot_be_instantiated(self):
        service, _, _ = build({**DOC, "name": "NoStart", "states": [
            {"name": "A"}, {"name": "B", "is_end_state": True, "outcome": "x"}]})
        with pytest.raises(InvalidStartState, match="no start state"):
            service.create_instance("NoStart")


class TestStoredFields:
    def test_ins_03_all_documented_fields_are_stored(self, svc):
        inst = svc.create_instance("Doc", ctx={"k": "v"}).instance
        assert inst.workflow == "Doc"
        assert inst.workflow_version == 1
        assert inst.state == "Draft"
        assert inst.state_entered_at is not None
        assert inst.created_at is not None
        assert inst.updated_at == inst.created_at
        assert inst.parent_id is None and inst.relation is None
        assert thaw(inst.ctx) == {"k": "v"}

    def test_ins_03_the_instance_is_pinned_to_the_published_version(self, svc):
        inst = svc.create_instance("Doc").instance
        assert inst.workflow_version == 1


class TestTerminalInstance:
    def test_ins_04_a_terminal_instance_is_detected(self, svc):
        inst = svc.create_instance("Doc").instance
        assert svc.is_terminal(inst) is False

        from workflow_engine.instances import Instance
        terminal = Instance(
            id="t-1", workflow="Doc", workflow_version=1, state="Approved",
            state_entered_at=inst.state_entered_at, created_at=inst.created_at,
            updated_at=inst.updated_at,
        )
        assert svc.is_terminal(terminal) is True

    def test_ins_04_a_terminal_instance_rejects_actions(self, svc):
        from workflow_engine.instances import Instance
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        terminal = Instance(
            id="t-1", workflow="Doc", workflow_version=1, state="Approved",
            state_entered_at=now, created_at=now, updated_at=now,
        )
        with pytest.raises(TerminalInstanceState, match="accepts no actions"):
            svc.ensure_not_terminal(terminal)

    def test_ins_04_a_non_terminal_instance_passes_the_check(self, svc):
        svc.ensure_not_terminal(svc.create_instance("Doc").instance)  # no raise


class TestReads:
    def test_ins_05_read_an_instance(self, svc):
        created = svc.create_instance("Doc")
        assert svc.get_instance(created.instance.id) == created.instance

    def test_ins_05_reading_an_unknown_instance_is_not_found(self, svc):
        with pytest.raises(InstanceNotFound):
            svc.get_instance("ghost")

    def test_ins_05_read_history_and_children(self, svc):
        parent = svc.create_instance("Doc").instance
        child = svc.create_instance("Audit", parent_id=parent.id, relation="audit").instance
        assert [h.to_state for h in svc.get_history(parent.id)] == ["Draft"]
        assert [c.id for c in svc.get_children(parent.id)] == [child.id]
        assert [c.id for c in svc.get_children(parent.id, "audit")] == [child.id]
        assert svc.get_children(parent.id, "absent") == []

    def test_ins_05_history_of_an_unknown_instance_is_not_found(self, svc):
        with pytest.raises(InstanceNotFound):
            svc.get_history("ghost")


class TestListing:
    def test_ins_06_list_without_filters(self, svc):
        svc.create_instance("Doc")
        svc.create_instance("Doc")
        svc.create_instance("Audit")
        assert svc.list_instances().total == 3

    def test_ins_06_filter_by_workflow_and_state(self, svc):
        a = svc.create_instance("Doc").instance
        svc.create_instance("Audit")
        assert [i.id for i in svc.list_instances(workflow="Doc")] == [a.id]
        assert [i.id for i in svc.list_instances(state="Draft")] == [a.id]
        assert svc.list_instances(state="Review").total == 0

    def test_ins_06_pagination(self, svc):
        ids = [svc.create_instance("Doc").instance.id for _ in range(5)]

        first = svc.list_instances(limit=2)
        assert [i.id for i in first] == ids[:2]
        assert first.total == 5 and first.has_more is True

        last = svc.list_instances(limit=2, offset=4)
        assert [i.id for i in last] == ids[4:]
        assert last.has_more is False

    def test_ins_06_filter_by_parent(self, svc):
        parent = svc.create_instance("Doc").instance
        child = svc.create_instance("Audit", parent_id=parent.id, relation="audit").instance
        page = svc.list_instances(parent_id=parent.id)
        assert [i.id for i in page] == [child.id]

    def test_ins_06_filter_by_terminal_resolves_end_states(self, svc):
        svc.create_instance("Doc")
        assert svc.list_instances(workflow="Doc", version=1, terminal=False).total == 1
        assert svc.list_instances(workflow="Doc", version=1, terminal=True).total == 0

    def test_ins_06_filter_by_terminal_needs_workflow_and_version(self, svc):
        with pytest.raises(InvalidInstance, match="needs both workflow and version"):
            svc.list_instances(terminal=True)

    def test_ins_06_a_bad_limit_or_offset_is_refused(self, svc):
        with pytest.raises(InvalidInstance):
            svc.list_instances(limit=0)
        with pytest.raises(InvalidInstance):
            svc.list_instances(offset=-1)


class TestContext:
    def test_ins_07_ctx_must_be_json_serialisable(self, svc):
        with pytest.raises(CtxNotSerializable):
            svc.create_instance("Doc", ctx={"when": datetime.now(timezone.utc)})

    def test_ins_07_ctx_must_be_an_object(self, svc):
        with pytest.raises(Exception):
            svc.create_instance("Doc", ctx=[1, 2, 3])

    def test_ins_07_ctx_is_size_limited(self):
        service, _, _ = build(DOC)
        service._max_ctx_bytes = 50
        with pytest.raises(CtxTooLarge):
            service.create_instance("Doc", ctx={"blob": "x" * 100})

    def test_ins_07_normalize_ctx_returns_a_frozen_copy(self):
        original = {"a": {"b": 1}}
        frozen = normalize_ctx(original)
        original["a"]["b"] = 2
        assert thaw(frozen) == {"a": {"b": 1}}
        with pytest.raises(TypeError):
            frozen["x"] = 1

    def test_ins_07_the_stored_ctx_is_isolated_from_the_caller(self, svc):
        payload = {"amount": 1}
        inst = svc.create_instance("Doc", ctx=payload).instance
        payload["amount"] = 999
        assert thaw(svc.get_instance(inst.id).ctx) == {"amount": 1}
