"""The real scenario: a full recruitment driven through the example JSONs.

This is the test a user would write after reading the README: three levels, real
UDFs from examples/udfs.py, real definitions, and the assertions on what actually
happened — not on internals.

The ctx keys are not guesses; they are what the example UDFs read:
  Application.resume_score >= 50  (screen_applicant)
  InterviewRound.score    >= 60   (score_interview)
evaluate_interview_results reads the interview CHILDREN from the engine, which is
why the application only reacts while it is in the Interviewing state.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workflow_engine import Config, Engine  # noqa: E402


@pytest.fixture
def engine():
    from examples.udfs import build_registry

    eng = Engine(Config(registry=build_registry()))
    eng.deploy(
        ROOT / "examples" / "Requisition.json",
        ROOT / "examples" / "Application.json",
        ROOT / "examples" / "InterviewRound.json",
    )
    yield eng
    eng.close()


def _recruit(engine, *, resume_score: int = 72, interview_score: int = 85):
    req = engine.create_instance(
        "Requisition", ctx={"title": "Backend Engineer"}
    ).instance
    app = engine.create_instance(
        "Application", parent_id=req.id, relation="application",
        ctx={"candidate": "Asha", "resume_score": resume_score},
    ).instance
    rnd = engine.create_instance(
        "InterviewRound", parent_id=app.id, relation="interview",
        ctx={"round": 1, "score": interview_score},
    ).instance
    return req, app, rnd


class TestThreeLevels:
    def test_the_tree_is_built_with_relations(self, engine):
        req, app, rnd = _recruit(engine)
        assert engine.get_instance(app.id).parent_id == req.id
        assert engine.get_instance(rnd.id).parent_id == app.id
        assert engine.get_instance(app.id).relation == "application"
        assert engine.get_instance(rnd.id).relation == "interview"

    def test_a_passing_interview_hires_and_fills_the_requisition(self, engine):
        req, app, rnd = _recruit(engine)

        engine.fire(app.id, "pass_screening", actor="ravi", roles={"recruiter"})
        assert engine.get_instance(app.id).state == "Interviewing"

        engine.fire(rnd.id, "submit_feedback", actor="meera", roles={"interviewer"})

        assert engine.get_instance(rnd.id).state == "Completed"
        assert engine.get_instance(app.id).state == "Hired"
        assert engine.get_instance(req.id).state == "Filled"

    def test_a_failing_interview_rejects_up_the_chain(self, engine):
        req, app, rnd = _recruit(engine, interview_score=20)
        engine.fire(app.id, "pass_screening", actor="ravi", roles={"recruiter"})
        engine.fire(rnd.id, "submit_feedback", actor="meera", roles={"interviewer"})

        assert engine.get_instance(rnd.id).state == "Failed"
        assert engine.get_instance(app.id).state == "Rejected"
        assert engine.get_instance(req.id).state == "Cancelled"

    def test_a_low_resume_score_is_rejected_by_the_udf(self, engine):
        """The UDF, not the engine, enforces the threshold."""
        from workflow_engine import TransitionRejected

        _, app, _ = _recruit(engine, resume_score=10)
        with pytest.raises(TransitionRejected):
            engine.fire(app.id, "pass_screening", actor="ravi", roles={"recruiter"})
        # nothing moved
        assert engine.get_instance(app.id).state == "Screening"

    def test_the_whole_chain_is_audited_at_every_level(self, engine):
        req, app, rnd = _recruit(engine)
        engine.fire(app.id, "pass_screening", actor="ravi", roles={"recruiter"})
        engine.fire(rnd.id, "submit_feedback", actor="meera", roles={"interviewer"})

        assert [h.to_state for h in engine.get_history(rnd.id)] == [
            "Scheduled", "Completed"
        ]
        assert [h.to_state for h in engine.get_history(app.id)] == [
            "Screening", "Interviewing", "Hired"
        ]
        assert [h.to_state for h in engine.get_history(req.id)] == ["Open", "Filled"]

        # the climb records WHO caused it and WHY
        parent_move = engine.get_history(req.id)[-1]
        assert parent_move.trigger == "child-event"
        assert parent_move.udf == "on_application_event"
        assert parent_move.actor == "meera"

    def test_the_child_event_carries_the_actor_upwards(self, engine):
        """PAR-05: the climb happens in the child's transaction, as the actor."""
        req, app, rnd = _recruit(engine)
        engine.fire(app.id, "pass_screening", actor="ravi", roles={"recruiter"})
        engine.fire(rnd.id, "submit_feedback", actor="meera", roles={"interviewer"})

        app_move = engine.get_history(app.id)[-1]
        assert app_move.actor == "meera"
        assert app_move.trigger == "child-event"


class TestTheScenarioAsDrawn:
    """The same run, viewed through VIZ — what a user actually looks at."""

    def test_the_finished_interview_shows_its_path(self, engine):
        _, _, rnd = _recruit(engine)
        engine.fire(engine.get_instance(rnd.id).parent_id, "pass_screening",
                    actor="ravi", roles={"recruiter"})
        engine.fire(rnd.id, "submit_feedback", actor="meera", roles={"interviewer"})

        out = engine.export_graph("InterviewRound", instance_id=rnd.id)
        assert 'state "Scheduled <<visited>>"' in out
        assert '<<current>>' in out
        assert "**taken**" in out

    def test_only_the_target_actually_reached_is_marked_taken(self, engine):
        """score_interview offers Completed OR Failed from one edge.

        A bug here would mark BOTH hops as taken, which reads as "the interview
        both passed and failed". The hop is what matters, not the transition.
        """
        _, _, rnd = _recruit(engine, interview_score=85)
        engine.fire(rnd.id, "submit_feedback", actor="meera", roles={"interviewer"})

        out = engine.export_graph("InterviewRound", instance_id=rnd.id)
        completed_line = next(
            ln for ln in out.splitlines() if "Scheduled --> Completed" in ln
        )
        failed_line = next(
            ln for ln in out.splitlines() if "Scheduled --> Failed" in ln
        )
        assert "**taken**" in completed_line
        assert "**taken**" not in failed_line

    def test_the_requisition_graph_shows_the_child_event_edges(self, engine):
        out = engine.export_graph("Requisition")
        assert "application / on_application_event" in out
        assert "P90D / stale_requisition_timeout" in out

    def test_the_hierarchy_shows_all_three_levels(self, engine):
        out = engine.export_hierarchy("Requisition")
        for name in ("Requisition", "Application", "InterviewRound"):
            assert name in out
        assert '-.->|"application 1..N"|' in out
        assert '-.->|"interview 1..N"|' in out
