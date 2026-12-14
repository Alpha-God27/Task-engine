"""Run the Payment workflow through both real scenarios, and draw both graphs.

    uv run python examples/payment_demo.py

Two things come out of this:

1. the two scenarios a payment actually takes — captured-then-settled, and
   declined-then-refunded — with the audit trail each leaves behind;
2. the diagrams, written to ``docs/diagrams/``.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workflow_engine import Config, Engine  # noqa: E402
from workflow_engine.testing import FakeClock  # noqa: E402
from examples.udfs import build_registry  # noqa: E402

W = 76


def rule(title: str) -> None:
    print(f"\n{'=' * W}\n{title}\n{'=' * W}")


def trail(engine, instance_id: str) -> None:
    for h in engine.get_history(instance_id):
        print(
            f"    {h.from_state or '(none)':<12} -> {h.to_state:<12} "
            f"{h.trigger:<10} {h.actor:<16} {h.udf or '-'}"
        )


def scenario_happy_path(engine) -> None:
    rule("Scenario 1: a payment that succeeds  (Initiated -> Settled)")
    pay = engine.create_instance(
        "Payment",
        ctx={"amount_cents": 12_500, "customer_email": "asha@example.test",
             "order_id": "ORD-1042"},
    ).instance
    print(f"  created   {pay.id[:8]}  state={eng.get_instance(pay.id).state}")

    engine.fire(pay.id, "authorize", actor="gateway",
                roles={"payment_service"})
    print(f"  authorized -> {eng.get_instance(pay.id).state}"
          f"   ref={eng.get_instance(pay.id).ctx['authorization_ref']}")

    engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})
    print(f"  captured   -> {eng.get_instance(pay.id).state}"
          f"   amount={eng.get_instance(pay.id).ctx['captured_amount_cents']}c")

    print("  ... P2D passes, the settlement timer fires")
    clock.advance(days=2, minutes=1)
    report = engine.run_scheduler_once()
    print(f"  scheduler fired {report.fired} timer(s)")
    print(f"  settled    -> {eng.get_instance(pay.id).state}")

    print("\n  audit trail:")
    trail(engine, pay.id)

    inst = engine.get_instance(pay.id)
    print(f"\n  outcome    {inst.completion_reason}")
    print(f"  ctx        authorized={inst.ctx['authorized_amount_cents']}c "
          f"captured={inst.ctx['captured_amount_cents']}c "
          f"settled={inst.ctx['settled_amount_cents']}c")


def scenario_declined(engine) -> None:
    rule("Scenario 2: a declined card  (Initiated -> Declined)")
    pay = engine.create_instance(
        "Payment",
        ctx={"amount_cents": 4_999, "declined_test_card": True,
             "customer_email": "ravi@example.test"},
    ).instance
    print(f"  created   {pay.id[:8]}  state={eng.get_instance(pay.id).state}")

    engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
    inst = engine.get_instance(pay.id)
    print(f"  authorize -> {inst.state}   reason={inst.ctx['decline_reason']}")
    print("\n  audit trail:")
    trail(engine, pay.id)

    print("\n  a declined payment accepts nothing further:")
    try:
        engine.fire(pay.id, "authorize", actor="gateway",
                    roles={"payment_service"})
    except Exception as exc:      # noqa: BLE001 - this is the point of the demo
        print(f"    refused: {type(exc).__name__}")


def scenario_three_levels(engine) -> None:
    rule("Scenario 2b: the three-level charge chain")
    print("  Payment -> PaymentCharge -> ChargeAttempt  (PAR-03)")
    print("  the middle level creates the leaf from inside its own UDF\n")

    pay = engine.create_instance("Payment", ctx={"amount_cents": 12_500}).instance
    charge = engine.create_instance(
        "PaymentCharge", parent_id=pay.id, relation="charge",
        ctx={"amount_cents": 12_500},
    ).instance
    print(f"  payment      {pay.id[:8]}  {eng.get_instance(pay.id).state}")
    print(f"    charge     {charge.id[:8]}  {eng.get_instance(charge.id).state}")

    print("\n  start the charge -> it creates the attempt itself")
    engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})
    attempts = engine.get_children(charge.id, "attempt")
    print(f"  charge -> {eng.get_instance(charge.id).state}"
          f"   (created {len(attempts)} attempt)")
    attempt = attempts[0]
    print(f"    attempt    {attempt.id[:8]}  {eng.get_instance(attempt.id).state}")

    before = {
        "payment": eng.get_instance(pay.id).state,
        "charge": eng.get_instance(charge.id).state,
        "attempt": eng.get_instance(attempt.id).state,
    }
    print("\n  the LEAF finishes; one transaction should climb two levels")
    engine.fire(attempt.id, "authorize", actor="gateway",
                roles={"payment_service"})
    after = {
        "payment": eng.get_instance(pay.id).state,
        "charge": eng.get_instance(charge.id).state,
        "attempt": eng.get_instance(attempt.id).state,
    }
    for level in ("attempt", "charge", "payment"):
        print(f"    {level:<9} {before[level]:<12} -> {after[level]}")

    print("\n  audit trail at every level:")
    for label, iid in (("payment", pay.id), ("charge", charge.id),
                       ("attempt", attempt.id)):
        print(f"    {label}:")
        trail(engine, iid)


def scenario_charge_declined(engine) -> None:
    rule("Scenario 2c: the charge is declined at the issuer (climbs as a failure)")
    pay = engine.create_instance("Payment", ctx={"amount_cents": 250_000}).instance
    charge = engine.create_instance(
        "PaymentCharge", parent_id=pay.id, relation="charge",
        ctx={"amount_cents": 250_000},
    ).instance
    engine.fire(charge.id, "start", actor="gateway", roles={"payment_service"})
    attempt = engine.get_children(charge.id, "attempt")[0]

    # 250000c is over the single-charge limit, so the leaf declines
    engine.fire(attempt.id, "authorize", actor="gateway",
                roles={"payment_service"})
    print(f"  attempt    {eng.get_instance(attempt.id).state}")
    print(f"  charge     {eng.get_instance(charge.id).state}")
    inst = eng.get_instance(pay.id)
    print(f"  payment    {inst.state}   reason={inst.ctx['decline_reason']}")
    print(f"  charge why {eng.get_instance(charge.id).ctx['charge_failure']}")


def scenario_refund(engine) -> None:
    rule("Scenario 3: refunds — the guard, then the real thing  (Captured -> Refunded)")

    # 3a. The guard: refund_payment refuses when ctx has no reason.
    #
    # This is worth seeing because `inputs=` does NOT help: inputs is recorded on
    # the history row for audit and is never merged into ctx (by design — a UDF
    # must not be able to launder caller data into decision fields). There is also
    # no public "patch ctx" call outside a transition. So the reason has to be in
    # ctx before the refund action is fired.
    pay = engine.create_instance(
        "Payment",
        ctx={"amount_cents": 8_000, "customer_email": "meera@example.test"},
    ).instance
    engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
    engine.fire(pay.id, "capture", actor="gateway", roles={"payment_service"})
    print(f"  3a captured -> {eng.get_instance(pay.id).state}")
    try:
        engine.fire(pay.id, "refund", actor="support", roles={"support"},
                    inputs={"note": "customer changed their mind"})
    except Exception as exc:      # noqa: BLE001 - the refusal is the point
        print(f"     refund refused: {type(exc).__name__}: {exc}")
    print(f"     still in -> {eng.get_instance(pay.id).state}   (nothing moved)")

    # 3b. The real refund: the reason was in ctx from the start.
    pay2 = engine.create_instance(
        "Payment",
        ctx={
            "amount_cents": 8_000,
            "customer_email": "meera@example.test",
            "refund_reason": "customer changed their mind",
        },
    ).instance
    engine.fire(pay2.id, "authorize", actor="gateway", roles={"payment_service"})
    engine.fire(pay2.id, "capture", actor="gateway", roles={"payment_service"})
    engine.fire(pay2.id, "refund", actor="support", roles={"support"})
    inst = engine.get_instance(pay2.id)
    print(f"\n  3b refunded -> {inst.state}   "
          f"amount={inst.ctx['refunded_amount_cents']}c   "
          f"reason={inst.ctx['refund_reason_text']!r}")
    print("\n  audit trail:")
    trail(engine, pay2.id)
    print("\n  the objective is on the row:",
          inst.completion_reason)


def scenario_expiry(engine) -> None:
    rule("Scenario 4: an authorization that expires unclaimed (P7D timer)")
    pay = engine.create_instance("Payment", ctx={"amount_cents": 1_500}).instance
    engine.fire(pay.id, "authorize", actor="gateway", roles={"payment_service"})
    print(f"  authorized -> {eng.get_instance(pay.id).state}")

    print("  ... 7 days pass with no capture")
    clock.advance(days=7, minutes=1)
    report = engine.run_scheduler_once()
    print(f"  scheduler fired {report.fired} timer(s) "
          f"(this payment's expiry, plus any earlier payment now due)")
    inst = engine.get_instance(pay.id)
    print(f"  expired    -> {inst.state}   reason={inst.ctx['expiry_reason']}")
    print("\n  audit trail:")
    trail(engine, pay.id)


if __name__ == "__main__":
    # A fixed clock so the timer scenarios are deterministic.
    clock = FakeClock(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc))
    eng = Engine(Config(registry=build_registry(), clock=clock))
    eng.deploy(
        ROOT / "examples" / "Payment.json",
        ROOT / "examples" / "PaymentCharge.json",
        ROOT / "examples" / "ChargeAttempt.json",
    )

    rule("Payment workflow: what it can do")
    print(eng.export_graph("Payment"))

    rule("The three-level hierarchy")
    print(eng.export_hierarchy("Payment"))

    scenario_happy_path(eng)
    scenario_declined(eng)
    scenario_three_levels(eng)
    scenario_charge_declined(eng)
    scenario_refund(eng)
    scenario_expiry(eng)
    eng.close()
