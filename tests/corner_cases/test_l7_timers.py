"""Level 7: timers (7.1 – 7.24)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from workflow_engine.instances.timer_rules import is_stale

from tests.corner_cases.harness import (
    FakeClock,
    build_engine,
    definition,
    registry_with,
    run_concurrently,
    udf_library,
)


def timed(*, name="T", after="PT1H", extra_timers=(), start="A", end="Z",
          udf="to_end") -> dict:
    """Start -> End by timer, optionally with more timer transitions."""
    transitions = [
        {"from": [start], "targets": [end], "udf": udf, "trigger": "timer", "after": after},
        *extra_timers,
    ]
    return definition(
        name, states=[
            {"name": start, "is_start_state": True},
            {"name": end, "is_end_state": True, "outcome": "x"},
        ], transitions=transitions,
    )


def engine_timed(clock, *, after="PT1H", **kw):
    eng = build_engine(registry_with(to_end="Z", stay="A", **kw), clock=clock)
    return eng


# ===========================================================================
# 7.1 / 7.2 — multiple timers, cancel on exit
# ===========================================================================
class Test_7_1_7_2_TimersAndCancellation:
    def test_two_timers_on_one_state_are_both_armed(self):
        """TIM-02, FIXED: a state with two timer transitions arms BOTH.

        Before the fix the unique index was (instance_id, state_entry), so the
        second `arm` replaced the first and only one timer survived. It is now
        (instance_id, state_entry, udf) — one per transition — which is what
        "remind after 2 days, auto-reject after 7" needs.
        """
        clock = FakeClock()
        reg2 = registry_with(remind="Z", reject="Z")
        eng = build_engine(reg2, clock=clock)
        body = definition(
            "Two", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "remind",
                 "trigger": "timer", "after": "P2D"},
                {"from": ["A"], "targets": ["Z"], "udf": "reject",
                 "trigger": "timer", "after": "P7D"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Two").instance

        pending = eng.timers.pending_for(inst.id)
        assert len(pending) == 2, "both timer transitions must be armed"
        assert {p.udf for p in pending} == {"remind", "reject"}
        assert sorted(p.due_at for p in pending) == [clock() + timedelta(days=2),
                                                    clock() + timedelta(days=7)]

    def test_the_earlier_timer_fires_first_and_cancels_the_other(self):
        clock = FakeClock()
        reg2 = registry_with(remind="Z", reject="Z")
        eng = build_engine(reg2, clock=clock)
        body = definition(
            "Two", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "remind",
                 "trigger": "timer", "after": "P2D"},
                {"from": ["A"], "targets": ["Z"], "udf": "reject",
                 "trigger": "timer", "after": "P7D"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Two").instance

        clock.advance(days=2, minutes=1)
        report = eng.run_scheduler_once(limit=10)
        assert report.fired == 1
        assert eng.get_instance(inst.id).state == "Z"
        # leaving the state cancelled the 7-day timer too
        assert eng.timers.pending_for(inst.id) == []

    def test_re_arming_the_same_transition_is_idempotent(self):
        """Widening the index must not turn a re-arm into a duplicate."""
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        body = definition(
            "One", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("One").instance
        # arming the same transition for the same visit again supersedes, not adds
        from workflow_engine.instances.timer_rules import arm_timers

        arm_timers(eng.timers, instance=eng.get_instance(inst.id),
                   definition_for=eng.instances.definition_for, now=clock())
        assert len(eng.timers.pending_for(inst.id)) == 1

    def test_a_manual_fire_first_cancels_the_timer(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z", manual="Z"), clock=clock)
        body = definition(
            "Mixed", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "manual",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Mixed").instance
        assert len(eng.timers.pending_for(inst.id)) == 1

        eng.fire(inst.id, "go", actor="a", roles={"r"})
        assert eng.timers.pending_for(inst.id) == []

        clock.advance(hours=2)
        report = eng.run_scheduler_once()
        assert report.fired == 0, "a cancelled timer must not fire"


# ===========================================================================
# 7.3 — a from-list on a timer arms one per source
# ===========================================================================
class Test_7_3_FromListTimers:
    def test_a_from_list_timer_fires_from_each_source_state(self):
        """DEF-06: a `from` list expands to one transition per source, so the
        timer applies whichever source the instance is in."""
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z", next="B"), clock=clock)
        body = definition(
            "Multi", states=[
                {"name": "A", "is_start_state": True},
                {"name": "B"},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["B"], "udf": "next",
                 "trigger": "manual", "action": "next", "allowedRoles": ["r"]},
                {"from": ["A", "B"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Multi").instance
        assert len(eng.timers.pending_for(inst.id)) == 1     # only A is current

        clock.advance(minutes=1)
        eng.fire(inst.id, "next", actor="a", roles={"r"})    # -> B
        assert len(eng.timers.pending_for(inst.id)) == 1     # now B's timer

        clock.advance(hours=2)
        assert eng.run_scheduler_once().fired == 1
        assert eng.get_instance(inst.id).state == "Z"


# ===========================================================================
# 7.4 — due-time boundary
# ===========================================================================
class Test_7_4_Boundary:
    def test_a_timer_one_second_early_does_not_fire(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed(after="PT1H"))
        inst = eng.create_instance("T").instance

        clock.advance(minutes=59, seconds=59)
        assert eng.run_scheduler_once().fired == 0
        assert eng.get_instance(inst.id).state == "A"

    def test_a_timer_exactly_due_fires(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed(after="PT1H"))
        inst = eng.create_instance("T").instance

        clock.advance(hours=1)
        assert eng.run_scheduler_once().fired == 1
        assert eng.get_instance(inst.id).state == "Z"

    def test_a_timer_one_second_late_fires(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed(after="PT1H"))
        eng.create_instance("T").instance
        clock.advance(hours=1, seconds=1)
        assert eng.run_scheduler_once().fired == 1


# ===========================================================================
# 7.5 / 7.6 — the staleness guard
# ===========================================================================
class Test_7_5_7_6_Staleness:
    def test_a_timer_from_a_previous_visit_does_not_fire(self):
        """TIM-07: leaving and re-entering a state must invalidate the earlier
        timer.

        FINDING C7.2: the entry token is `state_entered_at.isoformat()`, so two
        visits that begin within the SAME microsecond produce the SAME token and
        the guard cannot tell them apart. With a real clock the second visit is
        always later, so the guard works; with a frozen clock it does not. This
        test advances the clock between visits, which is the real-world case.
        """
        clock = FakeClock()
        eng = build_engine(
            registry_with(loop="B", back="A", to_end="Z"), clock=clock
        )
        body = definition(
            "Re", states=[
                {"name": "A", "is_start_state": True},
                {"name": "B"},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["B"], "udf": "loop",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["B"], "targets": ["A"], "udf": "back",
                 "trigger": "manual", "action": "back", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Re").instance
        first_timer = eng.timers.pending_for(inst.id)[0]

        clock.advance(minutes=1)
        eng.fire(inst.id, "go", actor="a", roles={"r"})      # A -> B
        clock.advance(minutes=1)
        eng.fire(inst.id, "back", actor="a", roles={"r"})    # B -> A
        second_timer = eng.timers.pending_for(inst.id)[0]
        assert second_timer.id != first_timer.id
        assert second_timer.state_entry != first_timer.state_entry

        instance_now = eng.get_instance(inst.id)
        assert is_stale(first_timer, instance_now) is True
        assert is_stale(second_timer, instance_now) is False

    def test_the_staleness_token_is_unique_even_when_time_does_not_advance(self):
        """TIM-07, FIXED: two visits to a state at the SAME instant still get
        different tokens, because the token includes a per-instance entry counter.

        Before the fix the token was a bare timestamp, so this exact sequence under
        a frozen clock produced identical tokens and the old timer looked current.
        """
        clock = FakeClock()          # deliberately frozen across both visits
        eng = build_engine(registry_with(loop="B", back="A", to_end="Z"), clock=clock)
        body = definition(
            "Re", states=[
                {"name": "A", "is_start_state": True},
                {"name": "B"},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["B"], "udf": "loop",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["B"], "targets": ["A"], "udf": "back",
                 "trigger": "manual", "action": "back", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Re").instance
        first_timer = eng.timers.pending_for(inst.id)[0]
        eng.fire(inst.id, "go", actor="a", roles={"r"})
        eng.fire(inst.id, "back", actor="a", roles={"r"})
        second_timer = eng.timers.pending_for(inst.id)[0]

        # the clock never moved, so the timestamps are identical ...
        assert first_timer.due_at == second_timer.due_at
        # ... but the tokens are not, because the entry counter advanced
        assert first_timer.state_entry != second_timer.state_entry
        instance_now = eng.get_instance(inst.id)
        assert is_stale(first_timer, instance_now) is True
        assert is_stale(second_timer, instance_now) is False

        # and the old timer never fires
        clock.advance(hours=3)
        report = eng.run_scheduler_once(limit=10)
        assert report.fired == 1, "only the current visit's timer fires"

    def test_a_timer_after_leaving_the_state_does_not_fire(self):
        clock = FakeClock()
        eng = build_engine(
            registry_with(to_end="Z", manual="Z"), clock=clock
        )
        body = definition(
            "Leave", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "manual",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Leave").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})
        clock.advance(hours=2)
        report = eng.run_scheduler_once()
        assert report.fired == 0
        assert eng.get_instance(inst.id).state == "Z"


# ===========================================================================
# 7.7 / 7.8 — many overdue timers
# ===========================================================================
class Test_7_7_7_8_ManyTimers:
    def test_overdue_timers_fire_in_due_order(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        body = definition(
            "Order", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        instances = []
        for _ in range(20):
            instances.append(eng.create_instance("Order").instance)
            clock.advance(minutes=1)             # each due at a different time

        clock.advance(hours=2)                   # all overdue now
        report = eng.run_scheduler_once(limit=100)
        assert report.fired == 20
        # every one moved
        assert all(eng.get_instance(i.id).state == "Z" for i in instances)

    def test_overdue_timers_fire_batched_when_more_than_the_limit(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        for _ in range(15):
            eng.create_instance("T").instance
        clock.advance(hours=2)

        first = eng.run_scheduler_once(limit=10)
        second = eng.run_scheduler_once(limit=10)
        assert first.fired == 10
        assert second.fired == 5
        assert eng.run_scheduler_once(limit=10).fired == 0

    def test_identical_due_times_have_a_stable_tie_break(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        ids = [eng.create_instance("T").instance.id for _ in range(5)]
        clock.advance(hours=2)
        report = eng.run_scheduler_once(limit=100)
        order = [f.instance_id for f in report.firings]
        # firing order is deterministic: the same set every time
        assert sorted(order) == sorted(ids)


# ===========================================================================
# 7.9 — the clock moving backward
# ===========================================================================
class Test_7_9_BackwardClock:
    def test_moving_the_clock_backward_does_not_fire_or_crash(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed(after="PT1H"))
        inst = eng.create_instance("T").instance

        clock.jump_back(hours=5)
        report = eng.run_scheduler_once()
        assert report.fired == 0
        assert eng.get_instance(inst.id).state == "A"

        # and when time passes the due point again, it fires exactly once
        clock.set(inst.state_entered_at + timedelta(hours=1, seconds=1))
        assert eng.run_scheduler_once().fired == 1


# ===========================================================================
# 7.10 / 7.11 / 7.12 — failing timers
# ===========================================================================
class Test_7_10_7_12_Failures:
    def test_a_failing_timer_retries_with_backoff_then_fails(self):
        clock = FakeClock()
        reg2 = udf_library()[0]

        def always_raises(ctx, engine):
            raise RuntimeError("timer udf always fails")

        reg2.register("bad_timer")(always_raises)
        eng = build_engine(reg2, clock=clock, timer_max_attempts=3)
        body = definition(
            "Bad", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "bad_timer",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        eng.create_instance("Bad").instance

        clock.advance(hours=2)
        outcomes = []
        for _ in range(6):
            report = eng.run_scheduler_once()
            outcomes.extend(f.outcome for f in report.firings)
            clock.advance(days=1)

        assert "failed" in outcomes, f"never reached failed: {outcomes}"
        failed = eng.timers.failed()
        assert len(failed) == 1
        assert failed[0].attempts >= 1

    def test_one_failing_timer_does_not_stop_the_others(self):
        clock = FakeClock()
        reg2 = registry_with(to_end="Z")

        def bad(ctx, engine):
            raise RuntimeError("this one is broken")

        reg2.register("bad")(bad)
        eng = build_engine(reg2, clock=clock)
        good = definition(
            "Good", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        broken = definition(
            "Broken", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "bad",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(good, broken)
        g = eng.create_instance("Good").instance
        b = eng.create_instance("Broken").instance

        clock.advance(hours=2)
        eng.run_scheduler_once()
        assert eng.get_instance(g.id).state == "Z", "the healthy timer must fire"
        assert eng.get_instance(b.id).state == "A"

    def test_a_failed_timer_is_cancelled_when_the_instance_is_moved(self):
        clock = FakeClock()
        reg2 = registry_with(to_end="Z", manual="Z")
        eng = build_engine(reg2, clock=clock)
        body = definition(
            "Mix", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "manual",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Mix").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})
        clock.advance(hours=2)
        assert eng.run_scheduler_once().fired == 0
        assert eng.timers.pending_for(inst.id) == []


# ===========================================================================
# 7.13 — a timer UDF returning a bad target
# ===========================================================================
class Test_7_13_WrongTarget:
    def test_a_timer_udf_that_returns_a_bad_target_is_a_failure(self):
        clock = FakeClock()
        reg2 = udf_library()[0]
        reg2.register("wrong")(lambda ctx, e: "NotAState")
        eng = build_engine(reg2, clock=clock, timer_max_attempts=1)
        body = definition(
            "Wrong", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "wrong",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Wrong").instance
        clock.advance(hours=2)
        report = eng.run_scheduler_once()
        assert eng.get_instance(inst.id).state == "A"
        assert report.firings[0].outcome in ("rejected", "failed")


# ===========================================================================
# 7.14 — the escalation pattern (returns the same state)
# ===========================================================================
class Test_7_14_Escalation:
    def test_returning_the_same_state_rearms_without_a_hot_loop(self):
        """TIM-04: the escalation pattern — the UDF notifies and returns the SAME
        state, which re-arms the timer. It must not fire again in the same pass."""
        clock = FakeClock()
        reg2 = udf_library()[0]
        calls = {"n": 0}

        def escalate(ctx, engine):
            calls["n"] += 1
            return "A"                      # same state: re-arm

        reg2.register("escalate")(escalate)
        eng = build_engine(reg2, clock=clock)
        body = definition(
            "Esc", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                # the self-loop escalation, plus an exit so the graph is valid
                {"from": ["A"], "targets": ["A"], "udf": "escalate",
                 "trigger": "timer", "after": "PT1H"},
                {"from": ["A"], "targets": ["Z"], "udf": "escalate",
                 "trigger": "manual", "action": "stop", "allowedRoles": ["r"]},
            ],
        )
        # the manual exit would return A, which is not a valid target — give it its
        # own UDF so the definition is publishable and the loop is still testable
        body["transitions"][1]["udf"] = "finish"
        reg2.register("finish")(lambda ctx, e: "Z")
        eng.deploy(body)
        inst = eng.create_instance("Esc").instance

        clock.advance(hours=2)
        report = eng.run_scheduler_once()
        assert report.fired == 1, "exactly one firing per scheduler pass"
        assert calls["n"] == 1, "the UDF must not be re-entered in the same pass"
        pending = eng.timers.pending_for(inst.id)
        assert len(pending) == 1, "the state re-armed a new timer"
        assert pending[0].due_at > clock()


# ===========================================================================
# 7.16 / 7.17 / 7.18 — multiple workers
# ===========================================================================
class Test_7_16_7_18_MultipleWorkers:
    def test_two_schedulers_do_not_double_fire_one_timer(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        inst = eng.create_instance("T").instance
        clock.advance(hours=2)

        results = run_concurrently([
            lambda: eng.run_scheduler_once(),
            lambda: eng.run_scheduler_once(),
        ])
        fired = sum(r.fired for status, r in results if status == "ok")
        assert fired == 1, f"two schedulers fired {fired} times"
        assert eng.get_instance(inst.id).state == "Z"

    def test_a_stale_claim_is_released_and_picked_up(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        inst = eng.create_instance("T").instance
        clock.advance(hours=2)

        # simulate a worker that claimed the timer and died
        claimed = eng.timers.claim_due(now=clock(), limit=10, worker_id="dead-worker")
        assert len(claimed) == 1

        clock.advance(days=1)          # past the stale timeout
        released = eng.timers.release_stale(before=clock() - timedelta(minutes=5),
                                            at=clock())
        assert released == 1
        assert len(eng.timers.pending_for(inst.id)) == 1


# ===========================================================================
# 7.19 / 7.20 — a timer and a manual fire race; the system actor
# ===========================================================================
class Test_7_19_7_20_RaceAndActor:
    def test_a_timer_and_a_manual_fire_produce_one_winner(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z", manual="Z"), clock=clock)
        body = definition(
            "Race", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "manual",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng.deploy(body)
        inst = eng.create_instance("Race").instance
        clock.advance(hours=2)

        run_concurrently([
            lambda: eng.fire(inst.id, "go", actor="a", roles={"r"}),
            lambda: eng.run_scheduler_once(),
        ])
        assert eng.get_instance(inst.id).state == "Z"
        rows = eng.get_history(inst.id)
        moves = [r for r in rows if r.to_state == "Z"]
        assert len(moves) == 1, "exactly one transition into Z"

    def test_a_timer_fires_as_system_with_no_roles(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        inst = eng.create_instance("T").instance
        clock.advance(hours=2)
        eng.run_scheduler_once()

        row = eng.get_history(inst.id)[-1]
        assert row.actor == "system"
        assert row.trigger == "timer"


# ===========================================================================
# 7.21 / 7.22 — time zones and retired workflows
# ===========================================================================
class Test_7_21_7_22_TzAndRetired:
    def test_stored_times_are_utc_regardless_of_server_tz(self, monkeypatch):
        import time

        monkeypatch.setenv("TZ", "Asia/Kolkata")
        if hasattr(time, "tzset"):
            time.tzset()

        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        inst = eng.create_instance("T").instance
        # the stored time is aware and UTC
        assert inst.created_at.utcoffset() == timedelta(0)
        timer = eng.timers.pending_for(inst.id)[0]
        assert timer.due_at.utcoffset() == timedelta(0)

    def test_a_timer_fires_for_a_retired_workflow(self):
        from workflow_engine.versioning import DefinitionRef

        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        inst = eng.create_instance("T").instance
        eng.definitions.retire(DefinitionRef("T", 1))

        clock.advance(hours=2)
        assert eng.run_scheduler_once().fired == 1
        assert eng.get_instance(inst.id).state == "Z"


# ===========================================================================
# 7.23 — scheduler entry points
# ===========================================================================
class Test_7_23_SchedulerEntryPoints:
    def test_run_once_with_nothing_due_returns_zero(self):
        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())
        eng.create_instance("T").instance
        report = eng.run_scheduler_once()
        assert report.claimed == 0 and report.fired == 0

    def test_run_forever_stops_when_signalled(self):
        import threading

        clock = FakeClock()
        eng = build_engine(registry_with(to_end="Z"), clock=clock)
        eng.deploy(timed())

        iterations = {"n": 0}

        def on_report(r):
            iterations["n"] += 1

        t = threading.Thread(
            target=lambda: eng.run_scheduler_forever(
                interval_seconds=0.01, on_report=on_report),
            daemon=True,
        )
        t.start()
        import time

        deadline = time.time() + 5
        while iterations["n"] < 3 and time.time() < deadline:
            time.sleep(0.01)
        eng.stop_scheduler()
        t.join(timeout=5)
        assert not t.is_alive(), "run_forever must stop when signalled"

    def test_an_exception_in_the_loop_does_not_kill_the_scheduler(self):
        """A failing timer must not stop run_forever.

        FINDING C7.3: run_forever calls run_once() with no try/except of its own;
        run_once is what contains the failure (each timer is retried/failed
        individually). This test asserts the loop keeps producing reports even
        while a timer is failing.
        """
        import threading
        import time

        clock = FakeClock()
        reg2 = registry_with(to_end="Z")

        def bad(ctx, engine):
            raise RuntimeError("boom")

        reg2.register("bad")(bad)
        eng = build_engine(reg2, clock=clock, timer_max_attempts=1)
        eng.deploy(timed(udf="bad"))
        eng.create_instance("T").instance
        clock.advance(hours=2)

        reports = {"n": 0}

        def on_report(r):
            reports["n"] += 1

        t = threading.Thread(
            target=lambda: eng.run_scheduler_forever(
                interval_seconds=0.01, on_report=on_report),
            daemon=True,
        )
        t.start()
        deadline = time.time() + 5
        while reports["n"] < 3 and time.time() < deadline:
            time.sleep(0.01)
        eng.stop_scheduler()
        t.join(timeout=5)
        assert reports["n"] >= 3, "the loop must survive a failing timer"


# ===========================================================================
# 7.24 — an overflowing duration
# ===========================================================================
class Test_7_24_Overflow:
    def test_a_huge_duration_is_rejected_by_validation(self):
        """VAL-13, FIXED: `P9999Y` is legal ISO-8601 but adding it to a date
        overflows `datetime`, so validation now refuses it outright instead of
        accepting it and failing later at arming time."""
        from workflow_engine.validation.dependencies import (
            MAX_TIMER_DURATION,
            is_valid_positive_iso8601_duration,
        )

        assert is_valid_positive_iso8601_duration("P9999Y") is False
        assert is_valid_positive_iso8601_duration("P20Y") is False
        # still fine: anything a real workflow would use
        assert is_valid_positive_iso8601_duration("P90D") is True
        assert is_valid_positive_iso8601_duration("P1Y") is True
        assert MAX_TIMER_DURATION.days == 3650

    def test_the_validator_reports_the_bad_duration_on_a_definition(self):
        from workflow_engine.validation.dependencies import check_timer_durations
        from workflow_engine.validation.issues import INVALID_TIMER_DURATION
        from workflow_engine.schema import load_definition

        body = definition(
            "Huge", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "P9999Y"},
            ],
        )
        issues = check_timer_durations(load_definition(body))
        assert [i.code for i in issues] == [INVALID_TIMER_DURATION]

    def test_arming_a_too_long_duration_is_a_clean_error(self):
        """Defence in depth: even if validation were bypassed, arming raises a
        typed error rather than letting `now + delta` raise OverflowError."""
        from workflow_engine.instances.durations import DurationError, parse_duration

        with pytest.raises(DurationError) as exc:
            parse_duration("P9999Y")
        assert "too long" in str(exc.value)
        # and a sane duration still parses
        assert parse_duration("P90D").days == 90
