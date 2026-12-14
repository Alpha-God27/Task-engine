"""OPS-03: one structured record per transition attempt.

The record is deliberately narrow: identity, transition and outcome. It never
includes `ctx`, `inputs` or any masked field, so turning logging up cannot leak
the data SEC-03 and SEC-05 protect.

A JSON formatter can read `record.workflow_engine`; with the default formatter the
message is still a useful one-liner. Logging must never break a transition, so a
failing handler is swallowed here rather than unwinding a committed move.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("workflow_engine.fire")


def classify(exc: BaseException) -> str:
    """Map an exception to the log's result vocabulary."""
    from workflow_engine.instances.errors import (
        ConcurrencyConflict,
        NotAuthorized,
        TerminalInstanceState,
        TransitionNotAllowed,
        TransitionError,
    )
    from workflow_engine.udf.errors import TransitionRejected

    if isinstance(exc, TransitionRejected):
        # A UDF's deliberate `Reject` carries no cause. The executor wraps an
        # unexpected exception in TransitionRejected WITH the original cause, and
        # that is a failure, not a policy refusal.
        return "failed" if getattr(exc, "cause", None) is not None else "rejected"
    if isinstance(exc, (NotAuthorized, TerminalInstanceState, TransitionNotAllowed, TransitionError)):
        return "rejected"
    if isinstance(exc, ConcurrencyConflict):
        return "failed"
    return "failed"


def emit(
    *,
    instance_id: str | None,
    workflow: str | None,
    workflow_version: int | None,
    action: str | None,
    trigger: str,
    actor: str | None,
    from_state: str | None,
    to_state: str | None,
    udf: str | None,
    duration_ms: float,
    result: str,
    error_code: str | None = None,
    idempotent_replay: bool = False,
    run_id: str | None = None,
) -> None:
    """Write one structured record. Never raises, never includes ctx."""
    payload: dict[str, Any] = {
        "instance_id": instance_id,
        "workflow": workflow,
        "workflow_version": workflow_version,
        "action": action,
        "trigger": trigger,
        "actor": actor,
        "from_state": from_state,
        "to_state": to_state,
        "udf": udf,
        "duration_ms": round(duration_ms, 3),
        "result": result,
        "error_code": error_code,
        "idempotent_replay": bool(idempotent_replay),
        "run_id": run_id,
    }
    if result == "failed":
        level = logging.ERROR
    elif result == "rejected":
        level = logging.WARNING
    else:
        level = logging.INFO
    message = (
        f"workflow fire {result} workflow={workflow} "
        f"{from_state or '<none>'}->{to_state or '<none>'} "
        f"action={action} trigger={trigger} udf={udf} actor={actor} "
        f"duration_ms={payload['duration_ms']}"
    )
    if error_code:
        message += f" error={error_code}"
    try:
        log.log(level, message, extra={"workflow_engine": payload})
    except Exception:      # noqa: BLE001 - logging must never break a move
        pass
