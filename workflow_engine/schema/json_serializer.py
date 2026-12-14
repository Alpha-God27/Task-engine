"""Workflow Definition Schema and Serializer conforming to tasks.md DEF-01 to DEF-10."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

from jsonschema import Draft202012Validator
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StringConstraints,
    ValidationError,
    field_validator,
)

NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]*$"
Name = Annotated[str, StringConstraints(pattern=NAME_PATTERN)]

TriggerType = Literal["manual", "timer", "child-event"]

SCHEMA_FILE_PATH = Path(__file__).parent / "workflow_definition.schema.json"


class Base(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
    )


class State(Base):
    """DEF-02: State attributes, plus optional enter/exit callbacks.

    `on_enter` / `on_exit` name functions registered in the callback registry.
    They run inside the transition's transaction, so a callback that raises rolls
    the whole move back (TRN-05) — the same guarantee a UDF gets.
    """

    name: Name
    is_start_state: bool = Field(
        False,
        validation_alias=AliasChoices("is_start_state", "isStartState"),
        serialization_alias="is_start_state",
    )
    is_end_state: bool = Field(
        False,
        validation_alias=AliasChoices("is_end_state", "isEndState"),
        serialization_alias="is_end_state",
    )
    label: str | None = None
    stage: str | None = None
    outcome: str | None = None
    form_id: str | None = Field(
        None,
        validation_alias=AliasChoices("form_id", "formId"),
        serialization_alias="form_id",
    )
    #: Callbacks run when this state is entered / left, in declaration order.
    on_enter: list[str] = Field(default_factory=list)
    on_exit: list[str] = Field(default_factory=list)


class Transition(Base):
    """DEF-03 & DEF-04: Transition attributes, plus before/after callbacks.

    `internal=True` is a transition that records the event but does NOT move the
    instance: no state change, no enter/exit callbacks, one history row. It exists
    for "something happened here" events that should not disturb the state — an
    audit ping, a retry counter, a note.
    """

    _original_index: int | None = PrivateAttr(default=None)

    from_states: list[Name] = Field(
        ...,
        validation_alias=AliasChoices("from", "from_states"),
        serialization_alias="from",
    )
    targets: list[Name] = Field(default_factory=list)
    udf: str
    trigger: TriggerType
    action: str | None = None
    allowed_roles: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowedRoles", "allowed_roles"),
        serialization_alias="allowedRoles",
    )
    relation: str | None = None
    after: str | None = None
    #: Callbacks run around the move: `before` in the old state, `after` in the new.
    before: list[str] = Field(default_factory=list)
    after_callbacks: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("afterCallbacks", "after_callbacks"),
        serialization_alias="afterCallbacks",
    )
    #: Record without moving (see the class docstring).
    internal: bool = False

    @property
    def original_index(self) -> int | None:
        return self._original_index

    @original_index.setter
    def original_index(self, val: int | None) -> None:
        self._original_index = val

    @field_validator("from_states", mode="before")
    @classmethod
    def _normalize_from(cls, value: Any) -> list[Name]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return value
        raise ValueError("'from' must be a state name or list of state names")


class WorkflowDefinition(Base):
    """DEF-01: Workflow defined as JSON with name, integer version, states, transitions and relations."""

    name: Name
    version: int = Field(ge=1)
    relations: dict[str, str] = Field(default_factory=dict)
    states: list[State] = Field(min_length=1)
    transitions: list[Transition] = Field(min_length=1)

    @field_validator("relations", mode="before")
    @classmethod
    def _normalize_relations(cls, value: Any) -> dict[str, str]:
        if isinstance(value, list):
            return {r: r for r in value}
        if isinstance(value, dict):
            return value
        raise ValueError("'relations' must be a dictionary or list of workflow names")


# --------------------------------------------------------------------------
# Load-time expansion & JSON Schema validation
# --------------------------------------------------------------------------
class DefinitionError(Exception):
    """All errors found during parsing or validation."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__(
            "invalid workflow definition:\n" + "\n".join(f"  - {e}" for e in errors)
        )


def format_validation_errors(exc: ValidationError) -> list[str]:
    lines = []
    for err in exc.errors():
        path = ""
        for part in err["loc"]:
            if isinstance(part, int):
                path += f"[{part}]"
            else:
                path += f".{part}" if path else str(part)
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"{path or '<root>'}: {msg}")
    return lines


def expand_from_lists(defn: WorkflowDefinition) -> WorkflowDefinition:
    """DEF-06: A from-list expands into one transition per source state at load time."""
    expanded: list[Transition] = []
    for orig_idx, t in enumerate(defn.transitions):
        orig_i = t.original_index if t.original_index is not None else orig_idx
        if len(t.from_states) <= 1:
            t_copy = t.model_copy()
            t_copy.original_index = orig_i
            expanded.append(t_copy)
        else:
            for src in t.from_states:
                t_copy = t.model_copy(update={"from_states": [src]})
                t_copy.original_index = orig_i
                expanded.append(t_copy)
    return defn.model_copy(update={"transitions": expanded})


def get_workflow_schema() -> dict[str, Any]:
    """DEF-09: Returns the JSON Schema describing the format."""
    return WorkflowDefinition.model_json_schema()


def save_workflow_schema(path: Path | str | None = None) -> Path:
    """Commit the published JSON Schema file."""
    target_path = Path(path) if path else SCHEMA_FILE_PATH
    schema_dict = get_workflow_schema()
    target_path.write_text(json.dumps(schema_dict, indent=2) + "\n", encoding="utf-8")
    return target_path


def validate_json_schema(data: dict[str, Any], schema: dict[str, Any] | None = None) -> list[str]:
    """DEF-09: Validates raw JSON dict against the published JSON Schema before graph validation."""
    if schema is None:
        if SCHEMA_FILE_PATH.exists():
            schema = json.loads(SCHEMA_FILE_PATH.read_text(encoding="utf-8"))
        else:
            schema = get_workflow_schema()

    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.path])
    error_messages = []
    for err in errors:
        path = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.path)
        path = path.lstrip(".") or "<root>"
        error_messages.append(f"{path}: {err.message}")
    return error_messages


def _plain_json(value: Any) -> Any:
    """Convert read-only containers (MappingProxyType, tuples) into plain JSON.

    A stored definition body is handed to the loader as a frozen mapping by the
    versioning layer. JSON Schema and pydantic both want plain dicts and lists.
    """
    if isinstance(value, Mapping):
        return {k: _plain_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_json(v) for v in value]
    return value


def load_definition(
    raw: dict | str | bytes | Path,
    *,
    validate_schema: bool = True,
    expand_from: bool = True,
) -> WorkflowDefinition:
    """DEF-10: Parse and validate a definition from dict, string, or file path.

    DEF-09: Checks JSON schema before graph validation.
    DEF-06: Expands from-lists at load time by default.
    """
    if isinstance(raw, Path):
        raw = raw.read_text(encoding="utf-8")
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DefinitionError([f"<root>: Invalid JSON text: {exc}"]) from exc
    elif isinstance(raw, Mapping):
        data = _plain_json(raw)
    else:
        raise DefinitionError(["<root>: Expected a mapping, string, bytes, or Path"])

    # DEF-09: Check JSON Schema before model instantiation
    if validate_schema:
        schema_errors = validate_json_schema(data)
        if schema_errors:
            raise DefinitionError(schema_errors)

    try:
        defn = WorkflowDefinition.model_validate(data)
        if expand_from:
            defn = expand_from_lists(defn)
        return defn
    except ValidationError as exc:
        raise DefinitionError(format_validation_errors(exc)) from exc
