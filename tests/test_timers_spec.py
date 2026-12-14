"""Section 8 of tasks.md: time based transitions (TIM-01 to TIM-13).

The clock is injected everywhere (TIM-11), so these tests never sleep.
"""

from datetime import datetime, timedelta, timezone

import pytest

from workflow_engine.instances import (
    InMemoryInstanceStore,
    InMemoryTimerStore,
    InstanceService,
    Scheduler,
    TimerStatus,
    TransitionService,
    backoff_delay,
    parse_duration,
)
from workflow_engine.instances.durations import DurationError
from workflow_engine.instances.timer_rules import is_stale, timers_for_state
from workflow_engine.schema import load_definition
from workflow_engine.udf.errors import Reject
from workflow_engine.udf.registry import UdfRegistry
from workflow_engine.versioning import DefinitionRef, DefinitionService, InMemoryDefinitionStore

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

# One state with an escalation timer (self loop), one with a forward timer.
TIMED = {
    "name": "Timed",
    "version": 1,
    "states": [
        {"name": "Waiting", "is_start_state": True},
        {"name": "Escalated"},
        {"name": "Done", "is_end_state": True, "outcome": "done"},
        {"name": "Expired", "is_end_state": True, "outcome": "expired"},
    ],
    "transitions": [
        {"from": ["Waiting"], "targets": ["Waiting"], "udf": "escalate",
         "trigger": "timer", "after": "PT1H"},
        {"from": ["Escalated"], "targets": ["Expired"], "udf": "expire",
         "trigger": "timer", "after": "PT2H"},
        {"from": ["Waiting"], "targets": ["Escalated"], "udf": "nudge",
         "trigger": "manual", "action": "nudge", "allowedRoles": ["ops"]},
        {"from": ["Waiting"], "targets": ["Done"], "udf": "finish",
         "trigger": "manual", "action": "finish", "allowedRoles": ["ops"]},
    ],
}

NO_TIMER = {
    "name": "NoTimer",
    "version": 1,
    "states": [
        {"name": "Open", "is_start_state": True},
        {"name": "Closed", "is_end_state": True, "outcome": "closed"},
    ],
    "transitions": [
        {"from": ["Open"], "targets": ["Closed"], "udf": "close",
         "trigger": "manual", "action": "close", "allowedRoles": ["ops"]},
    ],
}


class Clock:
    """TIM-11: fully controllable, never sleeps."""

    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)
        return self.now


def registry(**overrides) -> UdfRegistry:
    reg = UdfRegistry()
    targets = {"escalate": "Waiting", "expire": "Expired", "nudge": "Escalated",
               "finish": "Done", "close": "Closed"}
    for name, target in targets.items():
        fn = overrides.get(name)
        if fn is None:
            def make(t=target):
                def udf(ctx, engine):
                    return t
                return udf
            fn = make()
        reg.register(name)(fn)
    return reg


def build(body=TIMED, reg=None, retry_policy=3):
    store = InMemoryInstanceStore()
    timers = InMemoryTimerStore()
    clock = Clock()
    defs = DefinitionService(InMemoryDefinitionStore(), clock=clock, loader=load_definition)
    defs.save_draft(body)
    defs.publish(DefinitionRef(body["name"], body["version"]))
    insts = InstanceService(store, defs, clock=clock)
    insts.use_timers(timers)                      # TIM-02: arm from the start
    trs = TransitionService(store, insts, reg or registry(), clock=clock, timers=timers)
    sched = Scheduler(store, timers, insts, reg or registry(), clock=clock,
                      max_attempts=retry_policy)
    return store, timers, insts, trs, sched, clock


# --------------------------------------------------------------------------
class TestDurations:
    @pytest.mark.parametrize("text,seconds", [
        ("PT1H", 3600), ("PT30M", 1800), ("PT45S", 45), ("P1D", 86400),
        ("P1W", 604800), ("P1DT2H30M", 86400 + 9000), ("PT0.5H", 1800),
    ])
    def test_tim_01_iso8601_durations_parse(self, text, seconds):
        assert parse_duration(text) == timedelta(seconds=seconds)

    @pytest.mark.parametrize("bad", ["", "1H", "P", "PT", "P1D2H", "P0D", "PT0S", "weeks"])
    def test_tim_01_bad_durations_are_rejected(self, bad):
        with pytest.raises(DurationError):
            parse_duration(bad)

    @pytest.mark.parametrize("malformed", ["P1DT", "PT1H2", "P1DT2H3"])
    def test_tim_01_a_T_must_be_followed_by_a_time_component(self, malformed):
        """A 'T' with nothing after it, or unconsumed trailing text, is invalid."""
        with pytest.raises(DurationError):
            parse_duration(malformed)

    def test_tim_01_years_and_months_use_calendar_averages(self):
        assert parse_duration("P1Y") == timedelta(days=365.25)
        assert parse_duration("P1M") == timedelta(days=30.44)

    def test_tim_01_timers_are_read_from_the_definition(self):
        store, timers, insts, trs, sched, clock = build()
        defn = insts.definition_for(insts.create_instance("Timed").instance)
        found = timers_for_state(defn, "Waiting")
        assert len(found) == 1
        assert found[0].after == "PT1H" and found[0].duration == timedelta(hours=1)


class TestArming:
    def test_tim_02_entering_a_state_arms_its_timer(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        pending = timers.pending_for(inst.id)
        assert len(pending) == 1
        assert pending[0].from_state == "Waiting"
        assert pending[0].due_at == clock.now + timedelta(hours=1)   # TIM-01

    def test_tim_02_the_timer_counts_from_entry_into_the_state(self):
        store, timers, insts, trs, sched, clock = build()
        clock.advance(minutes=30)
        inst = insts.create_instance("Timed").instance
        due = timers.pending_for(inst.id)[0].due_at
        assert due == T0 + timedelta(minutes=30, hours=1)

    def test_tim_02_leaving_a_state_cancels_its_timer(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        trs.fire(inst.id, "finish", actor="o", roles={"ops"})
        assert store.get_instance(inst.id).state == "Done"
        assert timers.pending_for(inst.id) == []            # nothing left pending
        cancelled = [t for t in timers.all_timers() if t.status is TimerStatus.CANCELLED]
        assert len(cancelled) == 1

    def test_tim_02_a_state_without_a_timer_arms_nothing(self):
        store, timers, insts, trs, sched, clock = build(NO_TIMER)
        insts.create_instance("NoTimer").instance
        assert timers.all_timers() == []

    def test_tim_02_a_self_loop_rearms_the_timer(self):
        """TIM-04: escalation returns the same state, so a fresh timer is armed."""
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        first_due = timers.pending_for(inst.id)[0].due_at

        clock.advance(hours=1)
        report = sched.run_once()
        assert report.fired == 1
        assert store.get_instance(inst.id).state == "Waiting"      # self loop

        pending = timers.pending_for(inst.id)
        assert len(pending) == 1
        assert pending[0].due_at == clock.now + timedelta(hours=1)  # re-armed
        assert pending[0].due_at > first_due


class TestScheduler:
    def test_tim_03_a_timer_runs_as_actor_system(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        clock.advance(hours=1)
        sched.run_once()
        history = insts.get_history(inst.id)
        timer_row = [h for h in history if h.trigger == "timer"][0]
        assert timer_row.actor == "system"

    def test_tim_05_timers_are_stored_not_held_in_memory(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        # the store is a separate object; a fresh read finds the row
        assert timers.get(timers.pending_for(inst.id)[0].id) is not None

    def test_tim_06_the_same_timer_is_never_claimed_twice(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed")
        clock.advance(hours=2)

        first = timers.claim_due(now=clock.now, limit=10, worker_id="w1")
        second = timers.claim_due(now=clock.now, limit=10, worker_id="w2")
        assert len(first) == 1 and second == []
        assert first[0].claimed_by == "w1"
        assert first[0].status is TimerStatus.IN_PROGRESS

    def test_tim_07_a_stale_timer_does_not_move_the_instance(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        pending = timers.pending_for(inst.id)[0]

        # the instance leaves Waiting before the timer is due
        trs.fire(inst.id, "finish", actor="o", roles={"ops"})

        # someone re-arms the same row by hand to simulate a resurrected timer
        timers.arm(pending)
        clock.advance(hours=2)
        report = sched.run_once()
        assert report.fired == 0 and report.stale == 1
        assert store.get_instance(inst.id).state == "Done"       # untouched

    def test_tim_07_is_stale_reflects_state_and_entry(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        timer = timers.pending_for(inst.id)[0]
        assert is_stale(timer, inst) is False
        clock.advance(minutes=1)
        trs.fire(inst.id, "nudge", actor="o", roles={"ops"})
        moved = store.get_instance(inst.id)
        assert is_stale(timer, moved) is True

    def test_tim_08_a_repeated_delivery_is_idempotent(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        clock.advance(hours=1)
        sched.run_once()
        state_after = store.get_instance(inst.id).state
        history_after = len(insts.get_history(inst.id))

        # a duplicate delivery of the same timer (at-least-once)
        again = sched.run_once()
        assert again.fired == 0
        assert store.get_instance(inst.id).state == state_after
        assert len(insts.get_history(inst.id)) == history_after

    def test_tim_08_the_history_row_carries_a_timer_key(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        clock.advance(hours=1)
        sched.run_once()
        row = [h for h in insts.get_history(inst.id) if h.trigger == "timer"][0]
        assert row.idempotency_key.startswith("timer:")

    def test_tim_09_a_failing_udf_is_retried_with_backoff(self):
        def explode(ctx, engine):
            raise Reject("sms gateway down")

        store, timers, insts, trs, sched, clock = build(reg=registry(escalate=explode))
        inst = insts.create_instance("Timed").instance
        clock.advance(hours=1)
        report = sched.run_once()
        assert report.rejected == 1 and report.fired == 0

        pending = timers.pending_for(inst.id)
        assert len(pending) == 1
        assert pending[0].attempts == 1
        assert pending[0].last_error and "sms gateway down" in pending[0].last_error
        assert pending[0].due_at == clock.now + backoff_delay(1)

    def test_tim_09_after_max_attempts_the_timer_is_failed(self):
        def explode(ctx, engine):
            raise Reject("always down")

        store, timers, insts, trs, sched, clock = build(
            reg=registry(escalate=explode), retry_policy=2
        )
        inst = insts.create_instance("Timed").instance

        for _ in range(4):
            clock.advance(hours=2)
            sched.run_once()

        rows = timers.all_timers()
        assert any(t.status is TimerStatus.FAILED for t in rows)
        assert timers.failed()                       # OPS-05 report sees it
        assert store.get_instance(inst.id).state == "Waiting"

    def test_tim_09_backoff_grows_then_caps(self):
        assert backoff_delay(1) == timedelta(seconds=30)
        assert backoff_delay(2) == timedelta(seconds=60)
        assert backoff_delay(3) == timedelta(seconds=120)
        assert backoff_delay(50) == timedelta(seconds=30 * 64)

    def test_tim_10_all_stored_times_are_utc_aware(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        due = timers.pending_for(inst.id)[0].due_at
        assert due.tzinfo is not None
        assert due.utcoffset() == timedelta(0)

    def test_tim_11_the_clock_is_injectable(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed").instance
        assert sched.run_once().fired == 0          # not due yet
        clock.advance(hours=1)
        assert sched.run_once().fired == 1          # now due, no real sleep

    def test_tim_12_overdue_timers_fire_in_due_order(self):
        store, timers, insts, trs, sched, clock = build()
        a = insts.create_instance("Timed").instance
        clock.advance(minutes=30)
        b = insts.create_instance("Timed").instance
        assert a.id != b.id

        clock.advance(hours=2)                       # both are overdue now
        claimed = timers.claim_due(now=clock.now, limit=10, worker_id="w")
        assert [t.instance_id for t in claimed] == [a.id, b.id]   # oldest first

    def test_tim_13_run_once_returns_a_report(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed")
        clock.advance(hours=1)
        report = sched.run_once()
        assert report.claimed == 1 and report.fired == 1
        assert report.total_handled == 1
        assert report.firings[0].outcome == "fired"

    def test_tim_13_run_forever_stops_when_asked(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed")
        clock.advance(hours=1)

        seen = []

        def on_report(report):
            seen.append(report)
            sched.stop()                 # stop after the first pass

        sched.run_forever(interval_seconds=0, on_report=on_report)
        assert len(seen) == 1 and seen[0].fired == 1

    def test_tim_13_a_run_with_nothing_due_is_quiet(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed")
        report = sched.run_once()
        assert report.claimed == 0 and report.total_handled == 0


class TestSchedulerEdges:
    def test_a_timer_for_a_missing_instance_is_closed_out(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed").instance
        from workflow_engine.instances.timers import Timer

        ghost = Timer(
            id="ghost-1", instance_id="does-not-exist", workflow="Timed",
            workflow_version=1, from_state="Waiting", state_entry="x",
            due_at=T0, udf="escalate", targets=("Waiting",),
        )
        timers.arm(ghost)
        clock.advance(hours=2)
        report = sched.run_once()
        assert report.stale == 1
        assert timers.get("ghost-1").status is TimerStatus.COMPLETED

    def test_a_terminal_instance_with_a_leftover_timer_is_stale(self):
        store, timers, insts, trs, sched, clock = build()
        inst = insts.create_instance("Timed").instance
        pending = timers.pending_for(inst.id)[0]
        trs.fire(inst.id, "finish", actor="o", roles={"ops"})
        timers.arm(pending)                 # simulate a resurrected row
        clock.advance(hours=3)
        report = sched.run_once()
        assert report.stale == 1
        assert store.get_instance(inst.id).state == "Done"

    def test_release_stale_rearms_a_dead_workers_timer(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed")
        clock.advance(hours=1)
        [claimed] = timers.claim_due(now=clock.now, limit=1, worker_id="dead")
        assert claimed.status is TimerStatus.IN_PROGRESS

        clock.advance(minutes=10)
        released = timers.release_stale(before=clock.now - timedelta(minutes=5), at=clock.now)
        assert released == 1
        assert timers.pending_for(claimed.instance_id)[0].status is TimerStatus.PENDING

    def test_due_count_for_scheduler_lag(self):
        store, timers, insts, trs, sched, clock = build()
        insts.create_instance("Timed")
        assert timers.due_count(now=clock.now) == 0
        clock.advance(hours=1)
        assert timers.due_count(now=clock.now) == 1
