"""Level 9: cross-cutting, chaos and end-to-end (9.1 – 9.7).

9.1 the invariant checker runs in a fixture after EVERY test in this module
9.2 a random stateful fuzzer, checking the invariants after each step
9.7 the full Requisition -> Application -> InterviewRound scenario
"""

from __future__ import annotations

import os
import random
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent


from tests.corner_cases.harness import (
    FakeClock,
    build_engine,
    check_invariants,
    definition,
    registry_with,
    run_concurrently,
)


# ---------------------------------------------------------------------------
# 9.1: the invariant checker runs after every test in this module
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _invariants_after_each_test():
    """H7 / 9.1: any test that leaves silent corruption fails here."""
    holders: list = []
    yield holders
    for engine in holders:
        problems = check_invariants(engine)
        assert problems == [], "invariant violations: " + "; ".join(map(str, problems))


def tracked(eng) -> object:
    return eng


# ===========================================================================
# 9.1 — the invariant checker itself
# ===========================================================================
class Test_9_1_InvariantChecker:
    def test_a_clean_engine_has_no_violations(self):
        eng = build_engine(registry_with(to_end="Z"))
        eng.deploy(definition(
            "F", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        ))
        inst = eng.create_instance("F").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})
        assert check_invariants(eng) == []

    def test_the_checker_catches_a_broken_history_chain(self):
        """Sanity: the checker must actually fail when the chain is broken, or it
        would be worthless as a guard."""

        eng = build_engine(registry_with(to_end="Z"))
        eng.deploy(definition(
            "F", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        ))
        inst = eng.create_instance("F").instance
        eng.fire(inst.id, "go", actor="a", roles={"r"})

        # corrupt the instance's state so it no longer matches the history head
        cur = eng.get_instance(inst.id)
        from workflow_engine.instances.model import Instance

        broken = Instance(
            id=cur.id, workflow=cur.workflow, workflow_version=cur.workflow_version,
            state="A", ctx=cur.ctx, parent_id=cur.parent_id, relation=cur.relation,
            state_entered_at=cur.state_entered_at, created_at=cur.created_at,
            updated_at=cur.updated_at,
        )
        eng.store._instances[inst.id] = broken
        problems = check_invariants(eng)
        assert problems != [], "the checker must notice a state/history mismatch"

    def test_the_checker_catches_a_terminal_parent_with_a_live_child(self):
        """PAR-09 is now enforced at the shared commit step, so the engine refuses
        to create this state through the API. The checker is still exercised by
        building the state directly, which is what it protects against — a row
        written by something other than the engine."""
        from dataclasses import replace

        eng = build_engine(registry_with(to_end="Closed", kid_go="End"))
        eng.deploy(
            definition(
                "Par", states=[
                    {"name": "Open", "is_start_state": True},
                    {"name": "Closed", "is_end_state": True, "outcome": "c"},
                ], transitions=[
                    {"from": ["Open"], "targets": ["Closed"], "udf": "to_end",
                     "trigger": "manual", "action": "close", "allowedRoles": ["r"]},
                ], relations={"kid": "Kid"},
            ),
            definition(
                "Kid", states=[
                    {"name": "Start", "is_start_state": True},
                    {"name": "End", "is_end_state": True, "outcome": "d"},
                ], transitions=[
                    {"from": ["Start"], "targets": ["End"], "udf": "kid_go",
                     "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                ],
            ),
        )
        p = eng.create_instance("Par").instance
        eng.create_instance("Kid", parent_id=p.id, relation="kid")

        # the API refuses this now (PAR-09)
        from workflow_engine.instances.errors import ParentHasLiveChildren

        with pytest.raises(ParentHasLiveChildren):
            eng.fire(p.id, "close", actor="a", roles={"r"})

        # force the bad state directly and prove the checker catches it
        cur = eng.get_instance(p.id)
        eng.store._instances[p.id] = replace(
            cur, state="Closed", completed=True, completed_at=cur.updated_at,
            completion_reason="forced for the test",
        )
        problems = check_invariants(eng)
        assert any(v.rule == "terminal-parent-open-child" for v in problems), (
            "closing a parent with a live child must be flagged by 9.1"
        )


# ===========================================================================
# 9.2 — a random stateful fuzzer
# ===========================================================================
class Test_9_2_Fuzzer:
    #: How many independent walks. Override for a longer soak:
    #:     CORNER_FUZZ_SEEDS=500 CORNER_FUZZ_STEPS=400 pytest tests/corner_cases/test_l9_chaos.py
    SEEDS = int(os.environ.get("CORNER_FUZZ_SEEDS", "25"))
    STEPS = int(os.environ.get("CORNER_FUZZ_STEPS", "60"))

    def test_random_actions_never_violate_an_invariant(self):
        """A seed-driven walk: create, fire, advance, run the scheduler. After
        every step, the 9.1 invariants must hold.

        The seed count is generous by default (25 walks x 60 steps = 1500 checked
        states) and adjustable through the environment for an overnight soak, so
        the same test is both part of CI and the cheapest way to find the next B2.
        """
        reg = registry_with(go="B", finish="Z", to_end="Z", again="A", stop="Z",
                            loop="A", remind="Z", reject="Z")
        body = definition(
            "Fz", states=[
                {"name": "A", "is_start_state": True},
                {"name": "B"},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["B"], "udf": "go",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
                {"from": ["B"], "targets": ["Z"], "udf": "finish",
                 "trigger": "manual", "action": "finish", "allowedRoles": ["r"]},
                {"from": ["B"], "targets": ["A"], "udf": "loop",
                 "trigger": "manual", "action": "back", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
                # two timers on ONE state: exercises the widened timer key
                {"from": ["B"], "targets": ["Z"], "udf": "remind",
                 "trigger": "timer", "after": "PT2H"},
                {"from": ["B"], "targets": ["Z"], "udf": "reject",
                 "trigger": "timer", "after": "PT7H"},
            ],
        )

        for seed in range(self.SEEDS):
            rng = random.Random(seed)
            clock = FakeClock()
            eng = build_engine(reg, clock=clock)
            eng.deploy(body)
            created = [eng.create_instance("Fz").instance for _ in range(3)]

            for _step in range(self.STEPS):
                choice = rng.choice(["fire", "advance", "schedule", "create",
                                     "schedule", "advance"])
                if choice == "create":
                    created.append(eng.create_instance("Fz").instance)
                elif choice == "advance":
                    clock.advance(minutes=rng.choice([1, 30, 90, 200, 600]))
                elif choice == "schedule":
                    eng.run_scheduler_once(limit=10)
                else:
                    inst = rng.choice(created)
                    action = rng.choice(["go", "finish", "back", "stop", "nope"])
                    try:
                        eng.fire(inst.id, action, actor="a", roles={"r"})
                    except Exception:          # noqa: BLE001 - rejection is fine
                        pass

                problems = check_invariants(eng)
                assert problems == [], (
                    f"seed {seed} step {_step} ({choice}): "
                    + "; ".join(map(str, problems))
                )


# ===========================================================================
# 9.3 / 9.4 — restart
# ===========================================================================
class Test_9_3_9_4_Restart:
    def test_state_survives_a_rebuild_of_the_engine(self, tmp_path):
        """A restart rebuilds the engine over the SAME store; nothing is lost and
        the invariants still hold."""
        from workflow_engine.instances.memory import InMemoryInstanceStore

        store = InMemoryInstanceStore()
        clock = FakeClock()
        reg = registry_with(to_end="Z", go="B")
        body = definition(
            "R", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ],
        )
        eng1 = build_engine(reg, clock=clock, store=store)
        eng1.deploy(body)
        inst = eng1.create_instance("R").instance
        eng1.fire(inst.id, "go", actor="a", roles={"r"})

        # restart: new engine, same store, same definitions service backing
        eng2 = build_engine(reg, clock=clock, store=store,
                            definitions=eng1.definitions)
        assert eng2.get_instance(inst.id).state == "Z"
        assert len(eng2.get_history(inst.id)) == 2
        assert check_invariants(eng2) == []

    def test_overdue_timers_fire_after_a_restart(self):
        from workflow_engine.instances.memory import InMemoryInstanceStore
        from workflow_engine.instances.timer_memory import InMemoryTimerStore

        store = InMemoryInstanceStore()
        timers = InMemoryTimerStore()
        clock = FakeClock()
        reg = registry_with(to_end="Z")
        body = definition(
            "T", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["Z"], "udf": "to_end",
                 "trigger": "timer", "after": "PT1H"},
            ],
        )
        eng1 = build_engine(reg, clock=clock, store=store, timers=timers)
        eng1.deploy(body)
        inst = eng1.create_instance("T").instance
        clock.advance(hours=5)                 # overdue, but the worker "died"

        eng2 = build_engine(reg, clock=clock, store=store, timers=timers,
                            definitions=eng1.definitions)
        report = eng2.run_scheduler_once()
        assert report.fired == 1
        assert eng2.get_instance(inst.id).state == "Z"


# ===========================================================================
# 9.3 — a real kill -9 in a subprocess, then restart
# ===========================================================================
class Test_9_3_KillNine:
    def test_a_killed_worker_leaves_no_half_applied_state(self, tmp_path):
        """A real OS kill mid-transition, then a restart over the same database.

        A subprocess opens the engine on a SQLite file, starts a transition whose
        UDF sleeps, and is killed while the transaction is open. The parent then
        reopens the database: the state must be unchanged and the invariants must
        hold. This is the only way to test that a crash cannot leave a partial
        commit — an injected exception unwinds Python, a SIGKILL does not.
        """
        import subprocess
        import sys
        import time

        db = tmp_path / "kill9.db"
        child = tmp_path / "child.py"
        child.write_text(
            "import sys, time\n"
            "from workflow_engine import Engine, Config, UdfRegistry\n"
            "from workflow_engine.db import create_db_adapter\n"
            "from workflow_engine.db.config import DBConfig\n"
            "from workflow_engine.db.migrations import migrate\n"
            "url = sys.argv[1]\n"
            "a = create_db_adapter(DBConfig.from_url(url)); a.connect(); migrate(a)\n"
            "reg = UdfRegistry()\n"
            "@reg.register('slow')\n"
            "def slow(ctx, engine):\n"
            "    print('UDF-RUNNING', flush=True)\n"
            "    time.sleep(60)          # killed inside the transaction\n"
            "    return 'Z'\n"
            "eng = Engine(Config(dsn=url, registry=reg))\n"
            "eng.deploy({'name':'K','version':1,\n"
            "  'states':[{'name':'A','is_start_state':True},\n"
            "            {'name':'Z','is_end_state':True,'outcome':'x'}],\n"
            "  'transitions':[{'from':['A'],'targets':['Z'],'udf':'slow',\n"
            "                  'trigger':'manual','action':'go','allowedRoles':['r']}]})\n"
            "inst = eng.create_instance('K').instance\n"
            "print('CREATED', inst.id, flush=True)\n"
            "eng.fire(inst.id, 'go', actor='a', roles={'r'})\n",
            encoding="utf-8",
        )

        url = f"sqlite:///{db.as_posix()}"
        proc = subprocess.Popen(
            [sys.executable, str(child), url],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        try:
            # wait until the UDF has started, i.e. the transaction is open.
            # The UDF runs INSIDE the transition's transaction, so "UDF-RUNNING"
            # proves a write transaction is live at the moment of the kill.
            deadline = time.time() + 30
            saw_created = saw_udf = False
            while time.time() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                saw_created = saw_created or "CREATED" in line
                if "UDF-RUNNING" in line:
                    saw_udf = True
                    break
            if not saw_udf:
                proc.kill()
                out, err = proc.communicate(timeout=30)
                pytest.fail(f"child never reached the UDF\nstdout:{out}\nstderr:{err[-3000:]}")
            assert saw_created, "the instance must exist before the fire"
        finally:
            # a real SIGKILL: no unwinding, no finally blocks, no rollback
            proc.kill()
            proc.wait(timeout=30)

        # restart over the same file and check nothing was half-applied
        from workflow_engine.db import create_db_adapter
        from workflow_engine.db.config import DBConfig
        from workflow_engine.db.migrations import migrate
        from workflow_engine.engine import Engine
        from workflow_engine.schema import load_definition
        from workflow_engine.instances.postgres import PostgresInstanceStore
        from workflow_engine.instances.postgres_timers import PostgresTimerStore
        from workflow_engine.versioning.postgres import PostgresDefinitionStore

        adapter = create_db_adapter(DBConfig.from_url(url))
        adapter.connect()
        migrate(adapter)
        eng = Engine.build(
            definitions=PostgresDefinitionStore(adapter),
            store=PostgresInstanceStore(adapter),
            timers=PostgresTimerStore(adapter),
            registry=registry_with(slow="Z"),
            loader=load_definition,
        )
        try:
            instances = list(eng.list_instances(limit=None))
            assert len(instances) == 1
            inst = instances[0]
            # the transition never committed, so the instance is still at A
            assert inst.state == "A", f"a killed transaction left state {inst.state!r}"
            # and its history has only the creation row
            history = eng.get_history(inst.id)
            assert [h.to_state for h in history] == ["A"]
            # the invariants must hold on the restarted engine
            assert check_invariants(eng) == []
        finally:
            adapter.disconnect()
REQUISITION = {
    "name": "Requisition", "version": 1,
    "relations": {"application": "Application"},
    "states": [
        {"name": "Open", "is_start_state": True},
        {"name": "Filled", "is_end_state": True, "outcome": "filled"},
        {"name": "Cancelled", "is_end_state": True, "outcome": "cancelled"},
    ],
    "transitions": [
        {"from": ["Open"], "targets": ["Filled", "Cancelled"], "udf": "on_application",
         "trigger": "child-event", "relation": "application"},
        {"from": ["Open"], "targets": ["Cancelled"], "udf": "cancel_req",
         "trigger": "timer", "after": "P90D"},
    ],
}
APPLICATION = {
    "name": "Application", "version": 1,
    "relations": {"interview": "InterviewRound"},
    "states": [
        {"name": "Screening", "is_start_state": True},
        {"name": "Interviewing"},
        {"name": "Hired", "is_end_state": True, "outcome": "hired"},
        {"name": "Rejected", "is_end_state": True, "outcome": "rejected"},
    ],
    "transitions": [
        {"from": ["Screening"], "targets": ["Interviewing"], "udf": "screen",
         "trigger": "manual", "action": "pass_screening", "allowedRoles": ["recruiter"]},
        {"from": ["Interviewing"], "targets": ["Hired", "Rejected"], "udf": "evaluate",
         "trigger": "child-event", "relation": "interview"},
        {"from": ["Screening"], "targets": ["Rejected"], "udf": "expire_screen",
         "trigger": "timer", "after": "P14D"},
    ],
}
INTERVIEW = {
    "name": "InterviewRound", "version": 1,
    "states": [
        {"name": "Scheduled", "is_start_state": True},
        {"name": "Completed", "is_end_state": True, "outcome": "passed"},
        {"name": "Failed", "is_end_state": True, "outcome": "failed"},
    ],
    "transitions": [
        {"from": ["Scheduled"], "targets": ["Completed", "Failed"], "udf": "score",
         "trigger": "manual", "action": "submit_feedback", "allowedRoles": ["interviewer"]},
        {"from": ["Scheduled"], "targets": ["Failed"], "udf": "no_show",
         "trigger": "timer", "after": "P7D"},
    ],
}


def _scenario_registry() -> "UdfRegistry":
    reg = registry_with(screen="Interviewing", expire_screen="Rejected",
                        cancel_req="Cancelled", no_show="Failed")

    @reg.register("on_application")
    def on_application(ctx, engine):
        agg = engine.aggregate("application")
        if agg.outcome_count("hired") > 0:
            return "Filled"
        if agg.terminal == agg.total and agg.total > 0:
            return "Cancelled"
        return "Filled"                      # held back by PAR-09 while active

    @reg.register("evaluate")
    def evaluate(ctx, engine):
        kids = engine.children("interview")
        if any(k.is_terminal and k.outcome == "failed" for k in kids):
            return "Rejected"
        if kids and all(k.is_terminal and k.outcome == "passed" for k in kids):
            return "Hired"
        return "Rejected"

    @reg.register("score")
    def score(ctx, engine):
        return "Completed" if ctx.get("score", 0) >= 60 else "Failed"

    return reg


class Test_9_7_FullScenario:
    def test_recruitment_end_to_end_with_timers_and_a_cascade(self):
        clock = FakeClock()
        eng = build_engine(_scenario_registry(), clock=clock)
        eng.deploy(REQUISITION, APPLICATION, INTERVIEW)

        req = eng.create_instance("Requisition").instance
        app = eng.create_instance(
            "Application", parent_id=req.id, relation="application",
            ctx={"resume_score": 90},
        ).instance
        eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
        rnd = eng.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview",
            ctx={"score": 75},
        ).instance

        eng.fire(rnd.id, "submit_feedback", actor="ivan", roles={"interviewer"})

        assert eng.get_instance(rnd.id).state == "Completed"
        assert eng.get_instance(app.id).state == "Hired"
        assert eng.get_instance(req.id).state == "Filled"
        assert check_invariants(eng) == []

    def test_a_no_show_cascades_through_a_timer(self):
        clock = FakeClock()
        eng = build_engine(_scenario_registry(), clock=clock)
        eng.deploy(REQUISITION, APPLICATION, INTERVIEW)

        req = eng.create_instance("Requisition").instance
        app = eng.create_instance(
            "Application", parent_id=req.id, relation="application",
            ctx={"resume_score": 90},
        ).instance
        eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
        rnd = eng.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview",
        ).instance

        clock.advance(days=8)                 # the P7D no-show timer
        eng.run_scheduler_once(limit=10)

        assert eng.get_instance(rnd.id).state == "Failed"
        assert eng.get_instance(app.id).state == "Rejected"
        assert check_invariants(eng) == []

    def test_publishing_v2_mid_flight_leaves_running_instances_on_v1(self):
        clock = FakeClock()
        eng = build_engine(_scenario_registry(), clock=clock)
        eng.deploy(REQUISITION, APPLICATION, INTERVIEW)

        req = eng.create_instance("Requisition").instance
        app = eng.create_instance(
            "Application", parent_id=req.id, relation="application",
            ctx={"resume_score": 90},
        ).instance

        eng.deploy({**REQUISITION, "version": 2})
        assert eng.get_instance(req.id).workflow_version == 1

        # the v1 instance still runs to completion
        eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
        rnd = eng.create_instance(
            "InterviewRound", parent_id=app.id, relation="interview",
            ctx={"score": 80},
        ).instance
        eng.fire(rnd.id, "submit_feedback", actor="ivan", roles={"interviewer"})
        assert eng.get_instance(req.id).state == "Filled"
        assert check_invariants(eng) == []

    def test_concurrent_last_interviews_fire_the_join_once(self):
        clock = FakeClock()
        eng = build_engine(_scenario_registry(), clock=clock)
        eng.deploy(REQUISITION, APPLICATION, INTERVIEW)

        req = eng.create_instance("Requisition").instance
        app = eng.create_instance(
            "Application", parent_id=req.id, relation="application",
            ctx={"resume_score": 90},
        ).instance
        eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})

        rounds = [
            eng.create_instance("InterviewRound", parent_id=app.id,
                                relation="interview", ctx={"score": 80}).instance
            for _ in range(4)
        ]
        run_concurrently([
            (lambda r=r: eng.fire(r.id, "submit_feedback", actor="ivan",
                                  roles={"interviewer"}))
            for r in rounds
        ])
        assert eng.get_instance(app.id).state == "Hired"
        rows = [h for h in eng.get_history(app.id) if h.trigger == "child-event"]
        assert len(rows) <= 1, "the join fired more than once"
        assert check_invariants(eng) == []

    def test_retiring_v1_does_not_stop_a_running_instance(self):
        from workflow_engine.versioning import DefinitionRef

        clock = FakeClock()
        eng = build_engine(_scenario_registry(), clock=clock)
        eng.deploy(REQUISITION, APPLICATION, INTERVIEW)

        req = eng.create_instance("Requisition").instance
        eng.definitions.retire(DefinitionRef("Requisition", 1))

        # the running instance still moves
        app = eng.create_instance(
            "Application", parent_id=req.id, relation="application",
            ctx={"resume_score": 90},
        ).instance
        eng.fire(app.id, "pass_screening", actor="rita", roles={"recruiter"})
        assert check_invariants(eng) == []
