"""Typed errors for the UDF layer (API-04).

Only the families this section needs exist so far. Every error raised by this
package derives from UdfError, so a caller can catch them all in one place.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


class UdfError(Exception):
    """Base class for everything the udf package raises."""


# ------------------------------------------------------------ registration
class UdfRegistrationError(UdfError):
    """A UDF cannot be registered: bad name, bad signature, duplicate name,
    or a forbidden database import in its module (UDF-06)."""


class UdfNotFound(UdfError):
    """No UDF is registered under that name."""

    def __init__(self, name: str):
        super().__init__(f"UDF '{name}' is not registered")
        self.name = name


class ChildNotFoundError(UdfError):
    def __init__(self, child_id: str):
        super().__init__(f"child instance '{child_id}' was not found")
        self.child_id = child_id


# ------------------------------------------------------------ transitions
class TransitionRejected(UdfError):
    """The UDF said no (or failed). The instance state must stay unchanged.

    udf    name of the UDF that rejected the transition
    cause  the original exception, if the UDF crashed rather than refused
    """

    def __init__(
        self,
        message: str,
        *,
        udf: str | None = None,
        cause: BaseException | None = None,
    ):
        super().__init__(message)
        self.udf = udf
        self.cause = cause


class Reject(TransitionRejected):
    """Raise this inside a UDF to refuse a transition with a readable reason."""

    def __init__(self, reason: str):
        super().__init__(reason)


class UdfContractError(TransitionRejected):
    """The UDF broke the contract: wrong return type, non-JSON ctx,
    or use of the engine handle after it returned."""


class InvalidTargetError(UdfContractError):
    """UDF-04: the UDF returned a state that is not one of the transition's targets."""


class UndeclaredRelationError(UdfContractError):
    """The UDF used a relation the workflow does not declare (DEF-07)."""


# ------------------------------------------------------------ startup
class MissingUdfError(UdfError):
    """UDF-09: live instances depend on a UDF that is not registered."""

    def __init__(self, message: str, missing: Sequence[Any]):
        super().__init__(message)
        self.missing = list(missing)
