"""The Payment workflow: the two scenarios a real payment takes.

Written the way a payments team would test it — driven through the example JSON
and the real UDFs, asserting on money that moved and the audit trail left behind.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workflow_engine import Config, Engine, TerminalInstanceState, TransitionRejected  # noqa: E402
from workflow_engine.testing import FakeClock  # noqa: E402


@pytest.fixture
def clock():
    return FakeClock(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))


@pytest.fixture
def engine(clock):
    from examples.udfs import build_registry

    eng = Engine(Config(registry=build_registry(), clock=clock))
    eng.deploy(
        ROOT / "examples" / "Payment.json",
        ROOT / "examples" / "PaymentCharge.json",
        ROOT / "examples" / "ChargeAttempt.json",
    )
    yield eng
    eng.close()


def _payment(engine, **ctx):
    base = {"amount_cents": 12_500, "customer_email": "asha@example.test"}
    return engine.create_instance("Payment", ctx={**base, **ctx}).instance


class TestHappyPath:
    def test_authorize_capture_and_settle(self, engine, clock):
        pay = _payment(engine)
        assert engine.get_instance(pay.id).state == "Initiated"

        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        assert engine.get_instance(pay.id).state == "Authorized"

        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})
        assert engine.get_instance(pay.id).state == "Captured"

        clock.advance(days=2, minutes=1)
        engine.run_scheduler_once()
        assert engine.get_instance(pay.id).state == "Settled"

    def test_the_money_is_recorded_at_each_step(self, engine):
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})

        ctx = engine.get_instance(pay.id).ctx
        assert ctx["authorized_amount_cents"] == 12_500
        assert ctx["captured_amount_cents"] == 12_500
        assert ctx["authorization_ref"] == "auth_12500"

    def test_the_finished_payment_records_why_it_ended(self, engine, clock):
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})
        clock.advance(days=2, minutes=1)
        engine.run_scheduler_once()

        inst = engine.get_instance(pay.id)
        assert inst.completed
        assert "settle_payment" in inst.completion_reason


class TestDeclined:
    def test_a_declined_card_ends_the_payment(self, engine):
        pay = _payment(engine, declined_test_card=True)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})

        inst = engine.get_instance(pay.id)
        assert inst.state == "Declined"
        assert inst.ctx["decline_reason"] == "card issuer declined"

    def test_a_declined_payment_accepts_nothing_further(self, engine):
        pay = _payment(engine, declined_test_card=True)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})

        with pytest.raises(TerminalInstanceState):
            engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})

    def test_a_bad_amount_is_refused_and_nothing_moves(self, engine):
        pay = _payment(engine, amount_cents=0)
        with pytest.raises(TransitionRejected):
            engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        assert engine.get_instance(pay.id).state == "Initiated"


class TestRefund:
    def test_a_refund_needs_a_reason_in_ctx(self, engine):
        """`inputs=` does not satisfy this: inputs is audit-only, never ctx."""
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})

        with pytest.raises(TransitionRejected):
            engine.fire(pay.id, "refund", actor="support", roles={"support"},
                        inputs={"note": "customer changed their mind"})
        assert engine.get_instance(pay.id).state == "Captured"

    def test_a_refund_with_a_reason_completes(self, engine):
        pay = _payment(engine, refund_reason="damaged goods")
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "refund", actor="support", roles={"support"})

        inst = engine.get_instance(pay.id)
        assert inst.state == "Refunded"
        assert inst.ctx["refunded_amount_cents"] == 12_500
        assert inst.ctx["refund_reason_text"] == "damaged goods"


class TestExpiry:
    def test_an_uncaptured_authorization_expires(self, engine, clock):
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})

        clock.advance(days=7, minutes=1)
        engine.run_scheduler_once()

        inst = engine.get_instance(pay.id)
        assert inst.state == "Expired"
        assert "7 days" in inst.ctx["expiry_reason"]

    def test_capturing_before_the_deadline_cancels_the_timer(self, engine, clock):
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})

        clock.advance(days=7, minutes=1)
        engine.run_scheduler_once()
        # it settled via the P2D timer, it did NOT expire
        assert engine.get_instance(pay.id).state == "Settled"


class TestThreeLevelChain:
    """PAR-03: Payment -> PaymentCharge -> ChargeAttempt.

    The point is that ONE action at the leaf climbs two levels in one
    transaction, and that the middle level can create its own child from a UDF.
    """

    def _tree(self, engine):
        pay = engine.create_instance("Payment", ctx={"amount_cents": 12_500}).instance
        charge = engine.create_instance(
            "PaymentCharge", parent_id=pay.id, relation="charge",
            ctx={"amount_cents": 12_500},
        ).instance
        return pay, charge

    def test_the_hierarchy_is_three_deep(self, engine):
        out = engine.export_hierarchy("Payment")
        for name in ("Payment", "PaymentCharge", "ChargeAttempt"):
            assert name in out
        # dashed, cardinality-labelled edges: parent owns children
        assert '-.->|"charge 1..N"|' in out
        assert '-.->|"attempt 1..N"|' in out
        # the root is a stadium; every child is a trapezium, because a child
        # workflow is a process of its own. Orientation still encodes depth.
        assert '(["Payment<br/>' in out           # stadium = root
        assert '[/"PaymentCharge<br/>' in out     # trapezium = middle
        assert '[\\"ChargeAttempt<br/>' in out    # inverted trapezium = leaf

    def test_a_udf_can_create_the_third_level(self, engine):
        """PAR-02: the middle level spawns its own child from inside a UDF."""
        pay, charge = self._tree(engine)
        engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})

        assert engine.get_instance(charge.id).state == "Processing"
        attempts = engine.get_children(charge.id, "attempt")
        assert len(attempts) == 1
        assert engine.get_instance(attempts[0].id).state == "Queued"

    def test_a_leaf_change_climbs_two_levels(self, engine):
        pay, charge = self._tree(engine)
        engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})
        attempt = engine.get_children(charge.id, "attempt")[0]

        engine.fire(attempt.id, "authorize", actor="gateway",
                    roles={"payment_service"})

        assert engine.get_instance(attempt.id).state == "Approved"
        assert engine.get_instance(charge.id).state == "Succeeded"
        # the top level moved too, through Charging
        assert engine.get_instance(pay.id).state == "Authorized"

    def test_the_whole_climb_is_one_transaction(self, engine):
        """PAR-05: leaf, middle and root commit together."""
        pay, charge = self._tree(engine)
        engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})
        attempt = engine.get_children(charge.id, "attempt")[0]

        engine.fire(attempt.id, "authorize", actor="gateway",
                    roles={"payment_service"})

        for iid in (attempt.id, charge.id, pay.id):
            assert engine.get_history(iid)[-1].trigger in ("manual", "child-event")

    def test_a_declined_leaf_escalates_as_a_failure(self, engine):
        pay = engine.create_instance("Payment", ctx={"amount_cents": 250_000}).instance
        charge = engine.create_instance(
            "PaymentCharge", parent_id=pay.id, relation="charge",
            ctx={"amount_cents": 250_000},
        ).instance
        engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})
        attempt = engine.get_children(charge.id, "attempt")[0]

        engine.fire(attempt.id, "authorize", actor="gateway",
                    roles={"payment_service"})

        assert engine.get_instance(attempt.id).state == "Declined"
        assert engine.get_instance(charge.id).state == "Failed"
        assert engine.get_instance(pay.id).state == "Declined"
        assert "downstream" in engine.get_instance(pay.id).ctx["decline_reason"]

    def test_the_climb_carries_the_actor_to_every_level(self, engine):
        """PAR-05: the actor of the triggering fire is who the parent rows credit."""
        pay, charge = self._tree(engine)
        engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})
        attempt = engine.get_children(charge.id, "attempt")[0]

        engine.fire(attempt.id, "authorize", actor="issuer-bot",
                    roles={"payment_service"})

        assert engine.get_history(charge.id)[-1].actor == "issuer-bot"
        assert engine.get_history(pay.id)[-1].actor == "issuer-bot"

    def test_an_in_flight_charge_is_a_real_state_not_an_error(self, engine):
        """The 'not finished yet' answer must be a declared target (UDF-04).

        Payment gains `Charging` precisely so the join can say "still waiting"
        without raising, which would roll back the child's legitimate step.
        """
        pay, charge = self._tree(engine)
        engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})

        # the charge exists but no attempt has finished: Payment is mid-charge
        assert engine.get_instance(pay.id).state == "Charging"

    def test_the_payment_graph_shows_the_child_event_edges(self, engine):
        out = engine.export_graph("Payment")
        assert "[child] charge / on_charge_event" in out
        assert "Charging" in out


class TestAudit:
    def test_every_hop_is_recorded_with_actor_and_trigger(self, engine):
        pay = _payment(engine, refund_reason="duplicate order")
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})
        engine.fire(pay.id, "refund", actor="support", roles={"support"})

        rows = engine.get_history(pay.id)
        assert [(h.from_state, h.to_state) for h in rows] == [
            (None, "Initiated"),
            ("Initiated", "Authorized"),
            ("Authorized", "Captured"),
            ("Captured", "Refunded"),
        ]
        assert [h.trigger for h in rows] == ["create", "manual", "manual", "manual"]
        assert [h.actor for h in rows] == ["system", "gateway", "gateway", "support"]

    def test_a_timer_fire_is_attributed_to_the_system(self, engine, clock):
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
        clock.advance(days=7, minutes=1)
        engine.run_scheduler_once()

        last = engine.get_history(pay.id)[-1]
        assert last.trigger == "timer"
        assert last.actor == "system"
        assert last.udf == "expire_authorization"


class TestTheGraph:
    def test_timer_edges_are_marked(self, engine):
        out = engine.export_graph("Payment")
        assert "[timer] P7D / expire_authorization" in out
        assert "[timer] P2D / settle_payment" in out

    def test_the_decision_edge_offers_both_targets(self, engine):
        out = engine.export_graph("Payment")
        assert "Initiated --> Authorized" in out
        assert "Initiated --> Declined" in out

    def test_an_in_flight_payment_shows_its_path(self, engine):
        pay = _payment(engine)
        engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})

        out = engine.export_graph("Payment", instance_id=pay.id)
        assert 'state "Initiated <<visited>>"' in out
        assert 'state "Authorized <<current>>"' in out
        assert "**taken**" in out
