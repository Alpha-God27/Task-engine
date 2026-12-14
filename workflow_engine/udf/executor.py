"""UDF-02, UDF-03, UDF-04: run one UDF and enforce its contract.

    outcome = execute_udf(registry, call, ctx, backend)

On success you get the target state, the new ctx and the outbox effects, and the
CALLER commits them together with the state change and history row (TRN-05).
On any failure an exception is raised and nothing is returned, so there is
nothing the caller could accidentally commit.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from workflow_engine.instances.model import thaw
from workflow_engine.udf.errors import InvalidTargetError, TransitionRejected, UdfContractError
from workflow_engine.udf.handle import Effect, EngineHandle, HandleBackend, UdfCall
from workflow_engine.udf.registry import UdfRegistry


@dataclass(frozen=True)
class UdfOutcome:
    target: str
    ctx: dict[str, Any]
    effects: tuple[Effect, ...]


def execute_udf(
    registry: UdfRegistry,
    call: UdfCall,
    ctx: Mapping[str, Any],
    backend: HandleBackend,
) -> UdfOutcome:
    info = registry.get(call.udf_name)  # UdfNotFound if missing

    # UDF-03: the UDF works on a private copy. The caller's ctx is never touched,
    # so a failure cannot leave half-applied changes behind.
    #
    # thaw() is a deep, mutable copy of the frozen representation. deepcopy(dict())
    # was wrong: it is only a SHALLOW copy, and a nested MappingProxyType cannot be
    # pickled, so any workflow with nested ctx crashed before its UDF ran.
    working = thaw(ctx)
    handle = EngineHandle(call, backend)

    try:
        try:
            result = info.func(working, handle)
        except TransitionRejected as exc:  # includes Reject raised on purpose
            if exc.udf is None:
                exc.udf = call.udf_name
            raise
        except Exception as exc:
            raise TransitionRejected(
                f"UDF '{call.udf_name}' rejected the transition: "
                f"{type(exc).__name__}: {exc}",
                udf=call.udf_name,
                cause=exc,
            ) from exc

        # UDF-04: the answer must be one of the transition's targets
        if not isinstance(result, str):
            raise UdfContractError(
                f"UDF '{call.udf_name}' must return a target state name (str), "
                f"got {type(result).__name__}",
                udf=call.udf_name,
            )
        if result not in call.targets:
            raise InvalidTargetError(
                f"UDF '{call.udf_name}' returned '{result}', which is not one of "
                f"the transition's targets {list(call.targets)}",
                udf=call.udf_name,
            )

        # ctx is stored as JSON (INS-07), so it must still be serialisable
        try:
            json.dumps(working)
        except (TypeError, ValueError) as exc:
            raise UdfContractError(
                f"UDF '{call.udf_name}' left ctx in a state that is not JSON "
                f"serialisable: {exc}",
                udf=call.udf_name,
            ) from exc

        return UdfOutcome(target=result, ctx=working, effects=tuple(handle._effects))
    finally:
        handle._close()  # a stashed handle is useless after the UDF returns
