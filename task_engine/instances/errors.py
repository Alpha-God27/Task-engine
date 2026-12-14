"""Typed errors for the instance layer (API-04).

Every error raised by this package derives from InstanceError, so a caller can
catch them all in one place.
"""

from __future__ import annotations


class InstanceError(Exception):
    """Base class for everything the instances package raises."""


# ------------------------------------------------------------ lookups
class InstanceNotFound(InstanceError):
    """No instance is stored under that id."""

    def __init__(self, instance_id: str):
        super().__init__(f"instance '{instance_id}' was not found")
        self.instance_id = instance_id


class ParentNotFound(InstanceError):
    """A child was created under a parent id that does not exist."""

    def __init__(self, instance_id: str):
        super().__init__(f"parent instance '{instance_id}' was not found")
        self.instance_id = instance_id


class ParentNotActive(InstanceError):
    """PAR-02: the parent is in a terminal state, so it allows no new children."""

    def __init__(self, instance_id: str, state: str):
        super().__init__(
            f"parent instance '{instance_id}' is in terminal state '{state}' "
            "and cannot acquire new children"
        )
        self.instance_id = instance_id
        self.state = state


class DefinitionVersionMissing(InstanceError):
    """PER-04: an instance names a definition version that is not stored.

    This is the foreign key `workflow_instance_definition` refusing the insert.
    It used to surface as ParentNotFound, which pointed the caller at the wrong
    table entirely.
    """

    def __init__(self, workflow: str, version: int):
        super().__init__(
            f"workflow '{workflow}' version {version} does not exist, so an "
            "instance cannot be pinned to it"
        )
        self.workflow = workflow
        self.version = version


class DuplicateInstance(InstanceError):
    """An instance with that id already exists."""

    def __init__(self, instance_id: str):
        super().__init__(f"instance '{instance_id}' already exists")
        self.instance_id = instance_id


# ------------------------------------------------------------ creation rules
class InvalidStartState(InstanceError):
    """INS-02: the start state is missing, was not given when required, or is
    not one of the definition's start states."""


class InvalidRelation(InstanceError):
    """INS-01: the parent/relation pair is incomplete, or the relation is not
    declared by the parent's definition (DEF-07, VAL-14)."""


class InvalidInstance(InstanceError):
    """A stored record is malformed: empty id, naive timestamp, unknown state."""


# ------------------------------------------------------------ INS-04
class TerminalInstanceState(InstanceError):
    """INS-04: a terminal instance rejects every action."""

    def __init__(self, instance_id: str, state: str):
        super().__init__(
            f"instance '{instance_id}' is in terminal state '{state}' and accepts no actions"
        )
        self.instance_id = instance_id
        self.state = state


# ------------------------------------------------------------ TRN-01 / TRN-02
class TransitionError(InstanceError):
    """Base class for everything that can stop a manual transition."""


class TransitionNotAllowed(TransitionError):
    """TRN-01: no manual transition with that action leaves the current state."""

    def __init__(self, instance_id: str, state: str, action: str, available: list[str]):
        hint = f" available actions: {sorted(available)}" if available else " it has no manual actions"
        super().__init__(
            f"instance '{instance_id}' in state '{state}' has no manual action '{action}';{hint}"
        )
        self.instance_id = instance_id
        self.state = state
        self.action = action
        self.available = available


class ParentHasLiveChildren(TransitionError):
    """PAR-09: a parent cannot enter a terminal state while any child is running.

    Enforced at the shared commit step, so it applies however the parent moves — a
    manual action, a timer or a child event.

    Two ways out, both explicit:
      * let the children finish, then move the parent;
      * cancel them first with `engine.cancel_children(...)` inside the same UDF.
    """

    def __init__(self, instance_id: str, target_state: str, children: list[Any]):
        ids = ", ".join(c.id for c in children[:5])
        more = "" if len(children) <= 5 else f" and {len(children) - 5} more"
        super().__init__(
            f"instance '{instance_id}' cannot enter terminal state '{target_state}': "
            f"{len(children)} child instance(s) are still running ({ids}{more}). "
            "Let them finish, or cancel them first with engine.cancel_children(...)."
        )
        self.instance_id = instance_id
        self.target_state = target_state
        self.children = [c.id for c in children]


class NotAuthorized(TransitionError):
    """TRN-02 / API-04: the actor's roles do not intersect the transition's allowedRoles."""

    def __init__(self, instance_id: str, action: str, required: list[str], held: list[str]):
        super().__init__(
            f"action '{action}' on instance '{instance_id}' needs one of the roles "
            f"{sorted(required)}; the actor holds {sorted(held)}"
        )
        self.instance_id = instance_id
        self.action = action
        self.required = required
        self.held = held


class ConcurrencyConflict(TransitionError):
    """API-04: the instance moved to another state while this transition was in flight."""

    def __init__(self, instance_id: str, expected_state: str, actual_state: str):
        super().__init__(
            f"instance '{instance_id}' was in '{actual_state}', not '{expected_state}'; "
            "another transition won the race"
        )
        self.instance_id = instance_id
        self.expected_state = expected_state
        self.actual_state = actual_state


# ------------------------------------------------------------ INS-07
class InvalidContext(InstanceError):
    """INS-07: ctx must be a JSON object within the size limit."""


class CtxNotSerializable(InvalidContext):
    """ctx contains something json cannot store (a set, a datetime, an object)."""


class CtxTooLarge(InvalidContext):
    """ctx is larger than the configured limit once serialised."""
