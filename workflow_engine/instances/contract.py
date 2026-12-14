"""The contract every InstanceStore adapter must pass.

Your PostgreSQL adapter, or any other, proves itself like this:

    # tests/test_postgres_instance_store.py
    import pytest
    from workflow_engine.instances.contract import InstanceStoreContract

    class TestPostgresInstanceStore(InstanceStoreContract):
        @pytest.fixture
        def store(self):
            ...  # return a store on clean, empty instance tables

The `store` fixture must give every test a fresh, EMPTY store.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.instances.errors import (
    ConcurrencyConflict,
    DuplicateInstance,
    InstanceNotFound,
    ParentNotFound,
)
from workflow_engine.instances.model import HistoryEntry, Instance, thaw
from workflow_engine.instances.store import EffectRecord, FailedAttempt, InstanceFilter

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)


def _effect(kind: str, key: str = "k") -> EffectRecord:
    return EffectRecord(kind=kind, payload={"k": 1}, key=key)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def make_instance(
    instance_id: str = "i-1",
    *,
    workflow: str = "Doc",
    version: int = 1,
    state: str = "A",
    ctx: dict | None = None,
    parent_id: str | None = None,
    relation: str | None = None,
    minute: int = 0,
) -> Instance:
    when = at(minute)
    return Instance(
        id=instance_id,
        workflow=workflow,
        workflow_version=version,
        state=state,
        ctx=ctx or {},
        parent_id=parent_id,
        relation=relation,
        state_entered_at=when,
        created_at=when,
        updated_at=when,
    )


def make_history(
    instance: Instance,
    *,
    from_state: str | None = None,
    to_state: str | None = None,
    trigger: str = "create",
    actor: str = "tester",
    minute: int = 0,
) -> HistoryEntry:
    return HistoryEntry(
        instance_id=instance.id,
        from_state=from_state,
        to_state=to_state or instance.state,
        trigger=trigger,
        actor=actor,
        ctx=instance.ctx,
        at=at(minute),
    )


class InstanceStoreContract:
    @pytest.fixture
    def store(self):
        raise NotImplementedError("override the `store` fixture: return a fresh, empty store")

    # ------------------------------------------------------------ create and read
    def test_contract_insert_stores_the_instance_and_its_first_history_row(self, store):
        inst = make_instance(ctx={"amount": 10})
        store.insert_instance(inst, history=make_history(inst))

        got = store.get_instance("i-1")
        assert got is not None
        assert got.id == "i-1" and got.workflow == "Doc" and got.workflow_version == 1
        assert got.state == "A" and got.parent_id is None and got.relation is None
        assert thaw(got.ctx) == {"amount": 10}
        assert got.state_entered_at == at(0) and got.created_at == at(0)

        history = store.get_history("i-1")
        assert len(history) == 1
        assert history[0].from_state is None and history[0].to_state == "A"
        assert history[0].trigger == "create" and history[0].actor == "tester"

    def test_contract_get_of_unknown_returns_none_and_empty_history(self, store):
        assert store.get_instance("nope") is None
        assert store.get_history("nope") == []

    def test_contract_the_same_id_twice_conflicts_and_writes_nothing(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        with pytest.raises(DuplicateInstance):
            store.insert_instance(make_instance(ctx={"other": True}), history=make_history(make_instance()))
        assert thaw(store.get_instance("i-1").ctx) == {}

    def test_contract_a_child_needs_a_stored_parent(self, store):
        child = make_instance("c-1", parent_id="ghost", relation="items")
        with pytest.raises(ParentNotFound):
            store.insert_instance(child, history=make_history(child))
        assert store.get_instance("c-1") is None               # nothing was written

    def test_contract_a_child_with_a_stored_parent_is_accepted(self, store):
        parent = make_instance("p-1")
        store.insert_instance(parent, history=make_history(parent))
        child = make_instance("c-1", parent_id="p-1", relation="items", minute=1)
        store.insert_instance(child, history=make_history(child, minute=1))
        assert store.get_instance("c-1").parent_id == "p-1"

    # ------------------------------------------------------------ INS-02 / INS-03
    def test_contract_every_stored_field_round_trips(self, store):
        inst = make_instance(
            "i-3", workflow="Requisition", version=4, state="Open",
            ctx={"nested": {"a": [1, 2]}, "flag": None}, minute=7,
        )
        store.insert_instance(inst, history=make_history(inst, minute=7))
        got = store.get_instance("i-3")
        assert (got.workflow, got.workflow_version, got.state) == ("Requisition", 4, "Open")
        assert thaw(got.ctx) == {"nested": {"a": [1, 2]}, "flag": None}
        assert got.updated_at == at(7)

    def test_contract_the_returned_instance_cannot_change_the_store(self, store):
        inst = make_instance(ctx={"amount": 1})
        store.insert_instance(inst, history=make_history(inst))
        got = store.get_instance("i-1")
        try:
            got.ctx.__setitem__("hacked", True)
        except (TypeError, AttributeError):
            pass  # a read-only ctx is fine; a copy that can be changed is fine too
        assert thaw(store.get_instance("i-1").ctx) == {"amount": 1}

    def test_contract_the_callers_dict_is_not_kept_by_reference(self, store):
        original = {"amount": 1}
        inst = make_instance(ctx=original)
        store.insert_instance(inst, history=make_history(inst))
        original["amount"] = 999
        assert thaw(store.get_instance("i-1").ctx) == {"amount": 1}

    # ------------------------------------------------------------ PER-02 history
    def test_contract_history_is_append_only_and_ordered(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst, minute=0))
        store.append_history(make_history(inst, from_state="A", to_state="B", trigger="manual", minute=1))
        store.append_history(make_history(inst, from_state="B", to_state="C", trigger="timer", minute=2))

        history = store.get_history("i-1")
        assert [h.to_state for h in history] == ["A", "B", "C"]
        assert [h.trigger for h in history] == ["create", "manual", "timer"]
        assert history[1].from_state == "A"

    def test_contract_history_rejects_an_unknown_instance(self, store):
        with pytest.raises(InstanceNotFound):
            store.append_history(make_history(make_instance("ghost")))

    # ------------------------------------------------------------ PER-02 inputs
    def test_contract_history_records_the_caller_inputs(self, store):
        """PER-02: the row explains WHY a move happened, not only that it did."""
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        from workflow_engine.instances.model import HistoryEntry

        store.append_history(
            HistoryEntry(
                instance_id=inst.id, from_state="A", to_state="B", trigger="manual",
                actor="alice", ctx=inst.ctx, at=at(1), action="go", udf="u",
                inputs={"amount": 500, "note": "ok"},
            )
        )
        row = store.get_history(inst.id)[1]
        assert thaw(row.inputs) == {"amount": 500, "note": "ok"}

    # ------------------------------------------------------------ PER-07 retention
    def test_contract_redaction_clears_ctx_but_keeps_the_row(self, store):
        """PER-07: only the snapshot ages out; the audit row survives untouched."""
        inst = make_instance(ctx={"secret": "payload"})
        store.insert_instance(inst, history=make_history(inst, minute=0))
        store.append_history(
            make_history(inst, from_state="A", to_state="B", trigger="manual", minute=1)
        )
        store.append_history(
            make_history(inst, from_state="B", to_state="C", trigger="manual", minute=60)
        )

        # redact everything older than 30 minutes: the create and minute-1 rows
        redacted = store.redact_history_ctx(older_than=at(30))
        assert redacted == 2

        history = store.get_history(inst.id)
        assert len(history) == 3, "redaction must never remove rows"
        assert thaw(history[0].ctx) == {} and history[0].redacted is True
        assert thaw(history[1].ctx) == {} and history[1].redacted is True
        # audit columns are intact
        assert history[1].from_state == "A" and history[1].to_state == "B"
        assert history[1].trigger == "manual" and history[1].actor == "tester"
        # the recent row keeps its snapshot
        assert thaw(history[2].ctx) != {} and history[2].redacted is False

    def test_contract_a_redacted_row_is_not_redacted_twice(self, store):
        inst = make_instance(ctx={"a": 1})
        store.insert_instance(inst, history=make_history(inst))
        assert store.redact_history_ctx(older_than=at(10)) == 1
        assert store.redact_history_ctx(older_than=at(10)) == 0

    def test_contract_redaction_honours_a_limit(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst, minute=0))
        for m in (1, 2, 3):
            store.append_history(
                make_history(inst, from_state="A", to_state="B", trigger="manual", minute=m)
            )
        assert store.redact_history_ctx(older_than=at(60), limit=2) == 2

    # ------------------------------------------------------------ INS-05 children
    def test_contract_children_are_filtered_by_relation(self, store):
        parent = make_instance("p-1")
        store.insert_instance(parent, history=make_history(parent))
        for cid, relation, minute in (("c-1", "items", 1), ("c-2", "items", 2), ("c-3", "audit", 3)):
            child = make_instance(cid, parent_id="p-1", relation=relation, minute=minute)
            store.insert_instance(child, history=make_history(child, minute=minute))

        assert [c.id for c in store.get_children("p-1")] == ["c-1", "c-2", "c-3"]
        assert [c.id for c in store.get_children("p-1", "items")] == ["c-1", "c-2"]
        assert [c.id for c in store.get_children("p-1", "audit")] == ["c-3"]
        assert store.get_children("p-1", "absent") == []
        assert store.get_children("ghost") == []

    # ------------------------------------------------------------ INS-06 listing
    def test_contract_listing_filters_and_paginates(self, store):
        rows = [
            ("a-1", "Doc", 1, "Draft", 0),
            ("a-2", "Doc", 1, "Review", 1),
            ("a-3", "Doc", 2, "Draft", 2),
            ("b-1", "Other", 1, "Draft", 3),
        ]
        for iid, wf, ver, state, minute in rows:
            inst = make_instance(iid, workflow=wf, version=ver, state=state, minute=minute)
            store.insert_instance(inst, history=make_history(inst, minute=minute))

        assert [i.id for i in store.list_instances(InstanceFilter())] == ["a-1", "a-2", "a-3", "b-1"]
        assert [i.id for i in store.list_instances(InstanceFilter(workflow="Doc"))] == ["a-1", "a-2", "a-3"]
        assert [i.id for i in store.list_instances(InstanceFilter(workflow="Doc", version=2))] == ["a-3"]
        assert [i.id for i in store.list_instances(InstanceFilter(state="Draft"))] == ["a-1", "a-3", "b-1"]

        page = store.list_instances(InstanceFilter(), limit=2, offset=0)
        assert [i.id for i in page] == ["a-1", "a-2"]
        assert page.total == 4 and page.has_more is True

        last = store.list_instances(InstanceFilter(), limit=2, offset=2)
        assert [i.id for i in last] == ["a-3", "b-1"]
        assert last.total == 4 and last.has_more is False

        beyond = store.list_instances(InstanceFilter(), limit=10, offset=99)
        assert len(beyond) == 0 and beyond.total == 4

    def test_contract_listing_by_parent_and_state_set(self, store):
        parent = make_instance("p-1")
        store.insert_instance(parent, history=make_history(parent))
        for cid, state, minute in (("c-1", "X", 1), ("c-2", "Y", 2)):
            child = make_instance(cid, parent_id="p-1", relation="items", state=state, minute=minute)
            store.insert_instance(child, history=make_history(child, minute=minute))

        assert [i.id for i in store.list_instances(InstanceFilter(parent_id="p-1"))] == ["c-1", "c-2"]
        assert [i.id for i in store.list_instances(InstanceFilter(states=("X", "Y")))] == ["c-1", "c-2"]
        assert [i.id for i in store.list_instances(InstanceFilter(states=("Y",)))] == ["c-2"]

    def test_contract_get_instances_preserves_order_and_skips_missing(self, store):
        for iid, minute in (("a-1", 0), ("a-2", 1), ("a-3", 2)):
            inst = make_instance(iid, minute=minute)
            store.insert_instance(inst, history=make_history(inst, minute=minute))

        got = store.get_instances(["a-3", "ghost", "a-1"])
        assert [i.id for i in got] == ["a-3", "a-1"]

    # ------------------------------------------------------------ TRN-05
    def test_contract_a_transaction_commits_on_normal_exit(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        with store.transaction() as tx:
            tx.update_state(inst.id, expected_state="A", new_state="B", ctx={"x": 1}, at=at(1))
        got = store.get_instance(inst.id)
        assert got.state == "B"
        assert thaw(got.ctx) == {"x": 1}
        assert got.state_entered_at == at(1)

    def test_contract_a_transaction_rolls_back_every_write_on_exception(self, store):
        """TRN-05: the state change AND the history row must both be undone."""
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        before_history = len(store.get_history(inst.id))

        with pytest.raises(RuntimeError, match="simulated crash"):
            with store.transaction() as tx:
                tx.update_state(inst.id, expected_state="A", new_state="B", ctx={"leaked": True}, at=at(1))
                tx.append_history(make_history(inst, from_state="A", to_state="B", minute=1))
                tx.record_effects([_effect("notify")])
                raise RuntimeError("simulated crash")

        got = store.get_instance(inst.id)
        assert got.state == "A"                                   # state write undone
        assert thaw(got.ctx) == {}                                # ctx write undone
        assert len(store.get_history(inst.id)) == before_history   # history row undone

    def test_contract_effects_written_in_a_failed_transaction_are_discarded(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        with pytest.raises(RuntimeError):
            with store.transaction() as tx:
                tx.record_effects([_effect("notify")])
                raise RuntimeError("boom")
        assert store.effects == []

    def test_contract_effects_written_in_a_committed_transaction_survive(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        with store.transaction() as tx:
            tx.record_effects([_effect("notify")])
        assert [e.kind for e in store.effects] == ["notify"]

    def test_contract_update_state_refuses_a_stale_expected_state(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        with store.transaction() as tx:
            tx.update_state(inst.id, expected_state="A", new_state="B", ctx={}, at=at(1))
        with pytest.raises(ConcurrencyConflict):
            with store.transaction() as tx:
                tx.update_state(inst.id, expected_state="A", new_state="C", ctx={}, at=at(2))
        assert store.get_instance(inst.id).state == "B"

    def test_contract_update_state_on_an_unknown_instance_raises(self, store):
        with pytest.raises(InstanceNotFound):
            with store.transaction() as tx:
                tx.update_state("ghost", expected_state="A", new_state="B", ctx={}, at=at(0))

    # ------------------------------------------------------------ TRN-04
    def test_contract_history_can_be_found_by_idempotency_key(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        keyed = HistoryEntry(
            instance_id=inst.id, from_state="A", to_state="B", trigger="manual",
            actor="alice", ctx=inst.ctx, at=at(1), action="go", udf="u",
            idempotency_key="k-1",
        )
        store.append_history(keyed)

        with store.transaction() as tx:
            assert tx.find_by_idempotency_key(inst.id, "k-1") is not None
            assert tx.find_by_idempotency_key(inst.id, "k-1").to_state == "B"
            assert tx.find_by_idempotency_key(inst.id, "absent") is None
            assert tx.find_by_idempotency_key("ghost", "k-1") is None

    # ------------------------------------------------------------ TRN-06 / PER-03
    def test_contract_failed_attempts_survive_a_rollback(self, store):
        inst = make_instance()
        store.insert_instance(inst, history=make_history(inst))
        with pytest.raises(RuntimeError):
            with store.transaction() as tx:
                tx.update_state(inst.id, expected_state="A", new_state="B", ctx={}, at=at(1))
                raise RuntimeError("boom")
        store.record_failed_attempt(
            FailedAttempt(
                instance_id=inst.id, workflow="Doc", workflow_version=1, from_state="A",
                action="go", udf="u", actor="alice", error="RuntimeError: boom", at=at(1),
            )
        )
        stored = store.failed_attempts
        assert len(stored) == 1 and stored[0].instance_id == inst.id
        assert store.get_instance(inst.id).state == "A"
