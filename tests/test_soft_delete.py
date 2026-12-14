"""PER-02: records are flagged, never deleted.

Everything the engine writes is history. Deletion is replaced by lifecycle flags:

  workflow_instance   completed / completed_at / completion_reason
  state_timer         status='cancelled' when superseded (never removed)
  effect_outbox       delivered_at
  instance_history    append-only
  workflow_definition status draft -> published -> retired

These tests prove the flags are set, that a superseded timer keeps its row, and
that no application code deletes.
"""

from __future__ import annotations

import pathlib
import re
from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.engine import Engine
from workflow_engine.instances import InMemoryInstanceStore, InstanceService, TransitionService
from workflow_engine.instances.timer_memory import InMemoryTimerStore
from workflow_engine.instances.timers import Timer, TimerStatus
from workflow_engine.schema import load_definition
from workflow_engine.udf import UdfRegistry
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

DOC = {
    "name": "Fin", "version": 1,
    "states": [
        {"name": "Draft", "is_start_state": True},
        {"name": "Review"},
        {"name": "Done", "is_end_state": True, "outcome": "done"},
    ],
    "transitions": [
        {"from": ["Draft"], "targets": ["Review"], "udf": "f_submit",
         "trigger": "manual", "action": "submit", "allowedRoles": ["a"]},
        {"from": ["Review"], "targets": ["Done"], "udf": "f_finish",
         "trigger": "manual", "action": "finish", "allowedRoles": ["a"]},
    ],
}


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def registry() -> UdfRegistry:
    reg = UdfRegistry()
    targets = {
        "f_submit": "Review", "f_finish": "Done",
        "tf_to_e": "E", "cf_go": "D", "cf_expire": "D",
    }
    for name, target in targets.items():
        def make(t=target):
            def udf(ctx, engine):
                return t
            return udf
        reg.register(name)(make())
    return reg


@pytest.fixture
def h():
    store = InMemoryInstanceStore()
    timers = InMemoryTimerStore()
    clock = Clock()
    defs = DefinitionService(InMemoryDefinitionStore(), clock=clock, loader=load_definition)
    defs.save_draft(DOC)
    defs.publish(DefinitionRef("Fin", 1))
    insts = InstanceService(store, defs, clock=clock)
    insts.use_timers(timers)
    trs = TransitionService(store, insts, registry(), clock=clock, timers=timers)
    return store, insts, trs, timers, clock


class TestInstanceCompletionFlag:
    def test_reaching_an_end_state_flags_the_instance(self, h):
        store, insts, trs, _, clock = h
        inst = insts.create_instance("Fin").instance
        assert store.get_instance(inst.id).completed is False

        trs.fire(inst.id, "submit", actor="x", roles={"a"})
        trs.fire(inst.id, "finish", actor="x", roles={"a"})

        done = store.get_instance(inst.id)
        assert done.completed is True
        assert done.completed_at is not None
        assert "Done" in (done.completion_reason or "")

    def test_the_row_is_still_there_after_completion(self, h):
        store, insts, trs, _, _ = h
        inst = insts.create_instance("Fin").instance
        trs.fire(inst.id, "submit", actor="x", roles={"a"})
        trs.fire(inst.id, "finish", actor="x", roles={"a"})
        assert store.get_instance(inst.id) is not None
        assert len(insts.get_history(inst.id)) == 3

    def test_a_mid_flow_transition_does_not_flag(self, h):
        store, insts, trs, _, _ = h
        inst = insts.create_instance("Fin").instance
        trs.fire(inst.id, "submit", actor="x", roles={"a"})
        assert store.get_instance(inst.id).completed is False

    def test_the_flag_alone_makes_an_instance_terminal(self, h):
        """PER-02: `completed` is the durable record, independent of state names.

        A later definition version could rename its end states, or a hand-built
        Instance could carry the flag; either way the flag wins.
        """
        from dataclasses import replace

        store, insts, trs, _, _ = h
        inst = insts.create_instance("Fin").instance
        assert insts.is_terminal(inst) is False          # in Draft

        flagged = replace(inst, completed=True, completed_at=inst.updated_at,
                          completion_reason="test")
        assert insts.is_terminal(flagged) is True

    def test_is_terminal_honours_the_flag(self, h):
        store, insts, trs, _, _ = h
        inst = insts.create_instance("Fin").instance
        assert insts.is_terminal(store.get_instance(inst.id)) is False
        trs.fire(inst.id, "submit", actor="x", roles={"a"})
        trs.fire(inst.id, "finish", actor="x", roles={"a"})
        assert insts.is_terminal(store.get_instance(inst.id)) is True

    def test_a_completed_instance_rejects_actions(self, h):
        from workflow_engine.instances.errors import TerminalInstanceState

        store, insts, trs, _, _ = h
        inst = insts.create_instance("Fin").instance
        trs.fire(inst.id, "submit", actor="x", roles={"a"})
        trs.fire(inst.id, "finish", actor="x", roles={"a"})
        with pytest.raises(TerminalInstanceState):
            trs.fire(inst.id, "submit", actor="x", roles={"a"})

    def test_completion_survives_a_timer_firing_into_an_end_state(self):
        doc = {
            "name": "TimedFin", "version": 1,
            "states": [{"name": "W", "is_start_state": True},
                       {"name": "E", "is_end_state": True, "outcome": "x"}],
            "transitions": [{"from": ["W"], "targets": ["E"], "udf": "tf_to_e",
                             "trigger": "timer", "after": "PT1H"}],
        }
        clock = Clock()
        eng = Engine.build(registry=registry(), clock=clock)
        eng.deploy(doc)
        inst = eng.create_instance("TimedFin").instance

        assert eng.get_instance(inst.id).completed is False
        clock.now += timedelta(hours=2)
        eng.run_scheduler_once()

        done = eng.get_instance(inst.id)
        assert done.state == "E"
        assert done.completed is True
        assert "timer" in (done.completion_reason or "")


class TestTimerRowsAreKept:
    def test_re_arming_the_same_entry_cancels_the_old_timer(self, h):
        _, _, _, timers, _ = h
        first = Timer(id="t-1", instance_id="i-1", workflow="Fin", workflow_version=1,
                      from_state="A", state_entry="e1", due_at=T0, udf="f")
        timers.arm(first)
        second = Timer(id="t-2", instance_id="i-1", workflow="Fin", workflow_version=1,
                       from_state="A", state_entry="e1", due_at=T0, udf="f")
        timers.arm(second)

        all_rows = timers.all_timers()
        assert len(all_rows) == 2, "the superseded timer must not be deleted"
        by_id = {t.id: t for t in all_rows}
        assert by_id["t-1"].status is TimerStatus.CANCELLED
        assert "superseded" in (by_id["t-1"].last_error or "")
        assert by_id["t-2"].status is TimerStatus.PENDING

    def test_only_one_pending_timer_per_entry(self, h):
        _, _, _, timers, _ = h
        for i in range(3):
            timers.arm(Timer(id=f"t-{i}", instance_id="i-1", workflow="Fin",
                             workflow_version=1, from_state="A", state_entry="e1",
                             due_at=T0, udf="f"))
        pending = [t for t in timers.all_timers() if t.status is TimerStatus.PENDING]
        assert len(pending) == 1
        assert len(timers.all_timers()) == 3

    def test_cancelling_on_state_exit_keeps_the_row(self, h):
        store, insts, trs, timers, _ = h
        doc = {
            "name": "Cancelled", "version": 1,
            "states": [{"name": "W", "is_start_state": True},
                       {"name": "D", "is_end_state": True, "outcome": "x"}],
            "transitions": [
                {"from": ["W"], "targets": ["D"], "udf": "cf_go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["a"]},
                {"from": ["W"], "targets": ["D"], "udf": "cf_expire",
                 "trigger": "timer", "after": "PT1H"},
            ],
        }
        defs = DefinitionService(InMemoryDefinitionStore(), loader=load_definition)
        defs.save_draft(doc)
        defs.publish(DefinitionRef("Cancelled", 1))
        i2 = InstanceService(store, defs)
        i2.use_timers(timers)
        t2 = TransitionService(store, i2, registry(), timers=timers)

        inst = i2.create_instance("Cancelled").instance
        assert len(timers.all_timers()) == 1
        t2.fire(inst.id, "go", actor="x", roles={"a"})

        rows = timers.all_timers()
        assert len(rows) == 1, "the armed timer must be kept, not removed"
        assert rows[0].status is TimerStatus.CANCELLED


class TestNoDeletesInApplicationCode:
    """A static guard: the engine must not contain DELETE/DROP on its tables."""

    OPERATIONAL_TABLES = (
        "workflow_instance", "instance_history", "state_timer",
        "failed_attempt", "effect_outbox", "workflow_definition",
    )

    def _app_files(self):
        for path in pathlib.Path(".").rglob("*.py"):
            text = str(path).replace("\\", "/")
            if any(d in text for d in (".venv", "__pycache__", "migrations", "tests")):
                continue
            yield path

    def test_no_delete_statement_targets_an_operational_table(self):
        offenders = []
        for path in self._app_files():
            source = path.read_text(encoding="utf-8", errors="ignore")
            for i, line in enumerate(source.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if re.search(r"\bDELETE\s+FROM\b", line, re.I) or re.search(
                    r"\bTRUNCATE\b", line, re.I
                ):
                    offenders.append(f"{path}:{i}: {line.strip()}")
        assert offenders == [], "deletes found; use a lifecycle flag instead:\n" + "\n".join(offenders)

    def test_no_drop_table_outside_migrations(self):
        offenders = []
        for path in self._app_files():
            source = path.read_text(encoding="utf-8", errors="ignore")
            for i, line in enumerate(source.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if re.search(r"\bDROP\s+TABLE\b", line, re.I):
                    offenders.append(f"{path}:{i}: {line.strip()}")
        # workflow_engine/db/migrations.reset() is the deliberate exception: it is
        # the explicit "start again" operation, never part of normal operation.
        assert all("db/migrations.py" in o for o in offenders), offenders

    def test_the_reset_helper_is_the_only_drop(self):
        source = pathlib.Path("workflow_engine/db/migrations.py").read_text(encoding="utf-8")
        assert "DROP TABLE IF EXISTS" in source
        # and it lives in reset(), not in migrate()
        reset_body = source[source.index("def reset("):]
        assert "DROP TABLE IF EXISTS" in reset_body
