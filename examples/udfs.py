"""The UDFs the example definitions name, written as a small real application.

Each function is `udf(ctx, engine) -> target state name` (UDF-02). They are not
stubs: they read the instance's `ctx`, decide from real data, and enqueue
outbound notifications through the outbox (UDF-10) the way a real integration
would. Raising refuses the transition and leaves the state unchanged (UDF-03).
"""

from __future__ import annotations

from workflow_engine.udf import register_udf
from workflow_engine.udf.errors import Reject


# ---------------------------------------------------------------------------
# DocumentApproval
# ---------------------------------------------------------------------------
@register_udf("submit_for_review")
def submit_for_review(ctx, engine):
    """Draft -> UnderReview. A document needs a title before it can be reviewed."""
    if not ctx.get("title"):
        raise Reject("a document needs a title before it can be submitted")
    ctx["submitted_by"] = engine.actor
    engine.enqueue_effect("email", {
        "to": "reviewers@example.test",
        "subject": f"Review requested: {ctx['title']}",
    })
    return "UnderReview"


@register_udf("evaluate_review_approval")
def evaluate_review_approval(ctx, engine):
    """UnderReview -> Approved."""
    ctx["decision"] = "approved"
    ctx["decided_by"] = engine.actor
    engine.enqueue_effect("email", {
        "to": "authors@example.test",
        "subject": f"Approved: {ctx.get('title', 'document')}",
    })
    return "Approved"


@register_udf("evaluate_review_rejection")
def evaluate_review_rejection(ctx, engine):
    """UnderReview -> Rejected. A rejection must say why."""
    if not ctx.get("reason"):
        raise Reject("a rejection needs a reason in ctx['reason']")
    ctx["decision"] = "rejected"
    ctx["decided_by"] = engine.actor
    engine.enqueue_effect("email", {
        "to": "authors@example.test",
        "subject": f"Rejected: {ctx.get('title', 'document')}",
        "body": ctx["reason"],
    })
    return "Rejected"


@register_udf("handle_review_timeout")
def handle_review_timeout(ctx, engine):
    """The P7D timer: nobody reviewed in time, so it is rejected."""
    ctx["decision"] = "rejected"
    ctx["rejection_reason"] = "no reviewer responded within 7 days"
    return "Rejected"


# ---------------------------------------------------------------------------
# Requisition
# ---------------------------------------------------------------------------
@register_udf("on_application_event")
def on_application_event(ctx, engine):
    """Requisition reacts to an Application change (PAR-05, PAR-07).

    The decision reads child OUTCOMES, never their state names. Returning a
    terminal state while other applications are still running is fine: PAR-09
    makes the engine hold the move back until they finish.
    """
    agg = engine.aggregate("application")
    ctx["applications_total"] = agg.total
    ctx["applications_active"] = agg.active

    if agg.outcome_count("hired") > 0:
        return "Filled"                 # somebody was hired; the role is filled
    if agg.terminal == agg.total and agg.outcome_count("rejected") == agg.total:
        return "Cancelled"              # every candidate was rejected
    return "Filled"                     # blocked by PAR-09 until the others finish


@register_udf("cancel_requisition_udf")
def cancel_requisition_udf(ctx, engine):
    """Open -> Cancelled, by a hiring manager."""
    ctx["cancelled_by"] = engine.actor
    return "Cancelled"


@register_udf("stale_requisition_timeout")
def stale_requisition_timeout(ctx, engine):
    """The P90D timer: nobody touched this requisition for 90 days."""
    ctx["cancelled_reason"] = "stale for 90 days"
    return "Cancelled"


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
@register_udf("screen_applicant")
def screen_applicant(ctx, engine):
    """Screening -> Interviewing."""
    score = ctx.get("resume_score", 0)
    if score < 50:
        raise Reject(f"resume score {score} is below the 50 threshold; use reject_screening")
    ctx["screened_by"] = engine.actor
    ctx["resume_score"] = score
    return "Interviewing"


@register_udf("reject_applicant")
def reject_applicant(ctx, engine):
    """Screening -> Rejected."""
    ctx["outcome_reason"] = ctx.get("reason", "rejected during screening")
    engine.enqueue_effect("email", {
        "to": ctx.get("candidate_email", "candidate@example.test"),
        "subject": "Your application",
        "body": ctx["outcome_reason"],
    })
    return "Rejected"


@register_udf("expire_screening")
def expire_screening(ctx, engine):
    """The P14D timer: screening never happened."""
    ctx["outcome_reason"] = "screening expired after 14 days"
    return "Rejected"


@register_udf("evaluate_interview_results")
def evaluate_interview_results(ctx, engine):
    """Interviewing -> Hired | Rejected, decided from the interview outcomes."""
    interviews = engine.children("interview")
    if not interviews:
        raise Reject("an application with no interview cannot be evaluated")

    passed = [i for i in interviews if i.is_terminal and i.outcome == "passed"]
    failed = [i for i in interviews if i.is_terminal and i.outcome == "failed"]

    ctx["interviews_total"] = len(interviews)
    ctx["interviews_passed"] = len(passed)
    ctx["interviews_failed"] = len(failed)

    if failed:
        ctx["outcome_reason"] = f"{len(failed)} interview(s) failed"
        return "Rejected"
    if len(passed) == len(interviews):
        ctx["outcome_reason"] = "all interviews passed"
        engine.enqueue_effect("email", {
            "to": ctx.get("candidate_email", "candidate@example.test"),
            "subject": "Offer letter",
        })
        return "Hired"
    return "Rejected"


@register_udf("expire_interview")
def expire_interview(ctx, engine):
    """The P30D timer: the interview process stalled."""
    ctx["outcome_reason"] = "interview stage expired after 30 days"
    return "Rejected"


# ---------------------------------------------------------------------------
# InterviewRound
# ---------------------------------------------------------------------------
@register_udf("score_interview")
def score_interview(ctx, engine):
    """Scheduled -> Completed | Failed, from the interviewer's score."""
    score = ctx.get("score")
    if score is None:
        raise Reject("the interview needs a score in ctx['score']")
    ctx["score"] = score
    ctx["scored_by"] = engine.actor
    return "Completed" if score >= 60 else "Failed"


@register_udf("interview_no_show")
def interview_no_show(ctx, engine):
    """The P7D timer: the candidate never showed up."""
    ctx["no_show"] = True
    return "Failed"


# ---------------------------------------------------------------------------
# AuditCheck
# ---------------------------------------------------------------------------
@register_udf("evaluate_audit_result")
def evaluate_audit_result(ctx, engine):
    """PendingAudit -> AuditPassed | AuditFailed, from the findings."""
    findings = ctx.get("findings", 0)
    ctx["findings"] = findings
    ctx["audited_by"] = engine.actor
    if findings > 0:
        ctx["outcome_reason"] = f"{findings} finding(s) raised"
        return "AuditFailed"
    ctx["outcome_reason"] = "no findings"
    return "AuditPassed"


# ---------------------------------------------------------------------------
# Payment
# ---------------------------------------------------------------------------
@register_udf("authorize_payment")
def authorize_payment(ctx, engine):
    """Initiated -> Authorized | Declined, from the amount and the card."""
    amount = ctx.get("amount_cents")
    if not isinstance(amount, int) or amount <= 0:
        raise Reject("a payment needs a positive integer amount_cents")

    if ctx.get("declined_test_card"):
        ctx["decline_reason"] = "card issuer declined"
        return "Declined"

    # A real integration calls the processor here. The important part for the
    # workflow is that the DECISION comes from data, and the refusal to
    # authorise is a normal transition rather than an exception.
    ctx["authorized_amount_cents"] = amount
    ctx["authorized_by"] = engine.actor
    ctx["authorization_ref"] = ctx.get("authorization_ref", f"auth_{amount}")
    engine.enqueue_effect("email", {
        "to": ctx.get("customer_email", "customer@example.test"),
        "subject": f"Payment of {amount / 100:.2f} authorized",
    })
    return "Authorized"


@register_udf("capture_payment")
def capture_payment(ctx, engine):
    """Authorized -> Captured."""
    if ctx.get("authorization_ref") is None:
        raise Reject("cannot capture without an authorization_ref")
    ctx["captured_amount_cents"] = ctx["authorized_amount_cents"]
    ctx["captured_by"] = engine.actor
    return "Captured"


@register_udf("settle_payment")
def settle_payment(ctx, engine):
    """The P2D timer: captured funds settle to the merchant."""
    ctx["settled_amount_cents"] = ctx.get("captured_amount_cents", 0)
    return "Settled"


@register_udf("refund_payment")
def refund_payment(ctx, engine):
    """Captured -> Refunded. A refund needs a reason (same rule as a rejection)."""
    reason = ctx.get("refund_reason")
    if not reason:
        raise Reject("a refund needs a reason in ctx['refund_reason']")
    ctx["refunded_amount_cents"] = ctx.get("captured_amount_cents", 0)
    ctx["refund_reason_text"] = reason
    engine.enqueue_effect("email", {
        "to": ctx.get("customer_email", "customer@example.test"),
        "subject": f"Refund of {ctx['refunded_amount_cents'] / 100:.2f} issued",
        "body": reason,
    })
    return "Refunded"


@register_udf("expire_authorization")
def expire_authorization(ctx, engine):
    """The P7D timer: the authorization was never captured."""
    ctx["expiry_reason"] = "authorization not captured within 7 days"
    return "Expired"


# ---------------------------------------------------------------------------
# Payment -> PaymentCharge -> ChargeAttempt  (three levels, PAR-03)
# ---------------------------------------------------------------------------
@register_udf("start_charge")
def start_charge(ctx, engine):
    """PaymentCharge Queued -> Processing, spawning the third level.

    This is the point of the three-level chain: the middle workflow creates ITS
    child from inside a UDF (PAR-02), so one action at the top of the tree fans
    out two levels down.
    """
    if not ctx.get("amount_cents"):
        raise Reject("a charge needs amount_cents in ctx")
    attempt = engine.create_child("attempt", {"attempt_no": 1,
                                              "amount_cents": ctx["amount_cents"]})
    ctx["attempt_id"] = attempt.id
    return "Processing"


@register_udf("evaluate_attempt_result")
def evaluate_attempt_result(ctx, engine):
    """PaymentCharge Processing -> Succeeded | Failed, from the attempt's outcome.

    PAR-07: a join reads child OUTCOME, never child state names.

    UDF-04 requires the answer to be a declared target, so "still in flight" is
    the real state `AwaitingIssuer` rather than an exception. The transition
    declares [AwaitingIssuer, Succeeded, Failed] and fires from both Processing
    and AwaitingIssuer, so a child moving twice does not wedge the charge.
    """
    attempts = engine.children("attempt")
    if not attempts:
        return "AwaitingIssuer"

    approved = [a for a in attempts if a.is_terminal and a.outcome == "approved"]
    declined = [a for a in attempts if a.is_terminal and a.outcome == "declined"]

    ctx["attempts_total"] = len(attempts)
    ctx["attempts_approved"] = len(approved)
    ctx["attempts_declined"] = len(declined)

    if declined:
        ctx["charge_failure"] = "issuer declined the attempt"
        return "Failed"
    if len(approved) == len(attempts):
        return "Succeeded"
    return "AwaitingIssuer"          # in flight: a real, truthful state


@register_udf("authorize_charge_attempt")
def authorize_charge_attempt(ctx, engine):
    """ChargeAttempt Queued -> Approved | Declined, from the amount.

    The leaf decides on its own data; nothing above it is involved in the decision.
    """
    amount = ctx.get("amount_cents", 0)
    if amount <= 0:
        raise Reject("an attempt needs a positive amount")
    if amount > 100_000:
        ctx["decline_reason"] = "amount exceeds the single-charge limit"
        return "Declined"
    ctx["issuer_ref"] = f"iss_{amount}"
    return "Approved"


@register_udf("on_charge_event")
def on_charge_event(ctx, engine):
    """Payment reacts to its child charge — the TOP of a three-level chain.

    The leaf (ChargeAttempt) finishes, PaymentCharge reacts, and Payment reacts to
    that, all in one transaction (PAR-05). The decision reads child OUTCOME, never
    child state names (PAR-07).

    The protocol here matters: UDF-04 requires the return value to be one of the
    transition's declared targets, so "still in flight" cannot be an exception or
    an undeclared state. It maps to `Charging`, a real state that says exactly
    what is true. The transition declares targets [Charging, Authorized,
    Declined] and fires from both Initiated and Charging (DEF-06 expands the
    from-list), so repeated child moves are idempotent rather than stuck.
    """
    charges = engine.children("charge")
    if not charges:
        return "Charging"

    succeeded = [c for c in charges if c.is_terminal and c.outcome == "succeeded"]
    failed = [c for c in charges if c.is_terminal and c.outcome == "failed"]

    ctx["charges_total"] = len(charges)
    ctx["charges_succeeded"] = len(succeeded)
    ctx["charges_failed"] = len(failed)

    if failed:
        ctx["decline_reason"] = "the charge failed downstream"
        return "Declined"
    if len(succeeded) == len(charges):
        ctx["authorization_ref"] = ctx.get("authorization_ref", "auth_via_charge")
        return "Authorized"
    return "Charging"                # in flight: a real, truthful state


#: Every UDF name the example definitions reference. Asserting this in the demo
#: is what makes a missing UDF a loud error instead of a publish-time surprise.
EXAMPLE_UDF_NAMES = frozenset({
    "submit_for_review",
    "evaluate_review_approval",
    "evaluate_review_rejection",
    "handle_review_timeout",
    "on_application_event",
    "cancel_requisition_udf",
    "stale_requisition_timeout",
    "screen_applicant",
    "reject_applicant",
    "expire_screening",
    "evaluate_interview_results",
    "expire_interview",
    "score_interview",
    "interview_no_show",
    "evaluate_audit_result",
    "authorize_payment",
    "capture_payment",
    "settle_payment",
    "refund_payment",
    "expire_authorization",
    "start_charge",
    "evaluate_attempt_result",
    "authorize_charge_attempt",
    "on_charge_event",
})


def build_registry():
    """A registry holding every example UDF, ready for Engine.build(registry=...).

    The `@register_udf` decorators above registered into the module-level default
    registry; copying the functions into a fresh one keeps an engine built this
    way independent of that shared global.
    """
    from workflow_engine.udf import UdfRegistry
    from workflow_engine.udf.registry import default_registry

    registry = UdfRegistry()
    for name in EXAMPLE_UDF_NAMES:
        registry.add(name, default_registry.get(name).func)
    return registry
