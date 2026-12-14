"""Unit tests for the validation package internals (Issue, filtering, prefixing, runner options).

The canonical specification tests for VAL-01 to VAL-20 are in tests/test_tasks_spec.py.
"""

import pytest

from workflow_engine.schema import (
    DefinitionError,
    State,
    Transition,
    WorkflowDefinition,
)
from workflow_engine.validation import (
    Issue,
    ValidatorRegistry,
    ensure_valid,
    only_errors,
    only_warnings,
)
from workflow_engine.validation.bundle import _prefix


class TestValidationPackageInternals:
    def test_issue_str_representation(self):
        issue_err = Issue(severity="error", code="TEST_ERR", path="states[0]", message="Test error message")
        assert str(issue_err) == "ERROR   TEST_ERR  states[0]: Test error message"

        issue_warn = Issue(severity="warning", code="TEST_WARN", path="transitions[1]", message="Test warning")
        assert str(issue_warn) == "WARNING TEST_WARN  transitions[1]: Test warning"

    def test_only_errors_filtering(self):
        issues = [
            Issue(severity="error", code="E1", path="p1", message="m1"),
            Issue(severity="warning", code="W1", path="p2", message="m2"),
            Issue(severity="error", code="E2", path="p3", message="m3"),
        ]
        errors = only_errors(issues)
        assert len(errors) == 2
        assert [e.code for e in errors] == ["E1", "E2"]

    def test_only_warnings_filtering(self):
        issues = [
            Issue(severity="error", code="E1", path="p1", message="m1"),
            Issue(severity="warning", code="W1", path="p2", message="m2"),
            Issue(severity="warning", code="W2", path="p3", message="m3"),
        ]
        warnings = only_warnings(issues)
        assert len(warnings) == 2
        assert [w.code for w in warnings] == ["W1", "W2"]

    def test_bundle_issue_prefixing(self):
        issue = Issue(severity="error", code="SOME_CODE", path="states[0].name", message="duplicate state")
        prefixed = _prefix("MyWorkflow", issue)
        assert prefixed.severity == "error"
        assert prefixed.code == "SOME_CODE"
        assert prefixed.path == "MyWorkflow.states[0].name"
        assert prefixed.message == "[MyWorkflow] duplicate state"

    def test_validator_registry_defaults(self):
        reg = ValidatorRegistry()
        assert reg.udfs is None
        assert reg.roles is None
        assert reg.known_workflows == set()

    def test_ensure_valid_strict_escalation(self):
        """When strict=True, warnings cause ensure_valid to raise DefinitionError."""
        warn_wf = WorkflowDefinition(
            name="WarnWF",
            version=1,
            states=[
                State(name="S", is_start_state=True),
                State(name="E", is_end_state=True),  # warning: no outcome
            ],
            transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="u")],
        )
        # Non-strict returns issues list (warning is allowed)
        res = ensure_valid(warn_wf, strict=False)
        assert len(res) == 1
        assert res[0].severity == "warning"

        # Strict raises DefinitionError on warnings
        with pytest.raises(DefinitionError) as exc_info:
            ensure_valid(warn_wf, strict=True)
        assert any("END_STATE_WITHOUT_OUTCOME" in err for err in exc_info.value.errors)
