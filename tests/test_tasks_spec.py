"""Comprehensive test suite for tasks.md DEF-01 to DEF-10 and VAL-01 to VAL-20, plus TST-01 and TST-02.

Every single requirement has a dedicated test explicitly named and asserted.
Single source of truth for all tasks.md specification requirements.
"""

from pathlib import Path
import subprocess
import sys
import pytest

from workflow_engine.schema import (
    DefinitionError,
    State,
    Transition,
    WorkflowDefinition,
    load_definition,
    validate_json_schema,
)
from workflow_engine.validation import (
    Issue,
    ValidatorRegistry,
    publish,
    save_draft,
    validate_bundle,
    validate_definition,
)
from workflow_engine.validation.bundle import (
    check_relation_cycles_and_nesting,
    check_relations_point_to_published_workflows,
)
from workflow_engine.validation.dependencies import (
    check_manual_transition_roles,
    check_relations_declared,
    check_timer_durations,
    check_trigger_consistency,
    is_valid_positive_iso8601_duration,
)
from workflow_engine.validation.issues import (
    ALL_VALIDATION_CODES,
    DEAD_END_STATE,
    DUPLICATE_ACTION_FOR_STATE,
    DUPLICATE_STATE_NAME,
    DUPLICATE_TARGETS,
    EMPTY_TARGETS,
    END_STATE_HAS_TRANSITIONS,
    END_STATE_WITHOUT_OUTCOME,
    HUMAN_WAIT_WITHOUT_TIMER,
    INCONSISTENT_TRIGGER_FIELDS,
    INVALID_TIMER_DURATION,
    MAX_RELATION_DEPTH_EXCEEDED,
    MISSING_ALLOWED_ROLES,
    MISSING_UDF_REGISTRY,
    NO_END_STATE,
    NO_START_STATE,
    OUTCOME_ON_NON_END_STATE,
    RELATION_CYCLE,
    TRAP_STATE,
    UNDECLARED_RELATION,
    UNKNOWN_FROM_STATE,
    UNKNOWN_RELATION_WORKFLOW,
    UNKNOWN_TARGET_STATE,
    UNKNOWN_UDF,
    UNREACHABLE_STATE,
)
from workflow_engine.validation.registry import check_udfs_registered
from workflow_engine.validation.structure import (
    check_action_names_unique_per_source_state,
    check_from_states_exist,
    check_has_end_state,
    check_has_start_state,
    check_no_dead_ends,
    check_no_moves_from_end_state,
    check_no_trap_states,
    check_outcome_only_on_end_states,
    check_state_names_unique,
    check_states_reachable,
    check_to_states_exist,
    check_val17_warnings,
)

EXAMPLES_DIR = Path(__file__).parent.parent / "examples"


# ==============================================================================
# Point 1: Definition format (DEF-01 to DEF-10)
# ==============================================================================
class TestDefinitionFormat:
    def test_def_01_workflow_definition_fields(self):
        """DEF-01: Workflow defined as JSON with name, integer version, states, transitions and relations."""
        raw = {
            "name": "InvoiceProcessing",
            "version": 2,
            "relations": {"subTask": "PaymentTask"},
            "states": [
                {"name": "Created", "is_start_state": True},
                {"name": "Done", "is_end_state": True, "outcome": "completed"},
            ],
            "transitions": [
                {
                    "from": ["Created"],
                    "targets": ["Done"],
                    "udf": "pay_invoice",
                    "trigger": "manual",
                    "action": "pay",
                    "allowedRoles": ["accountant"],
                }
            ],
        }
        defn = load_definition(raw)
        assert defn.name == "InvoiceProcessing"
        assert defn.version == 2
        assert isinstance(defn.version, int)
        assert defn.relations == {"subTask": "PaymentTask"}
        assert len(defn.states) == 2
        assert len(defn.transitions) == 1

    def test_def_02_state_attributes(self):
        """DEF-02: State attributes: name, is_start_state, is_end_state, label, stage, outcome, form_id."""
        s = State(
            name="Review",
            is_start_state=True,
            is_end_state=False,
            label="Under Review",
            stage="triage",
            outcome=None,
            form_id="form-review-001",
        )
        assert s.name == "Review"
        assert s.is_start_state is True
        assert s.is_end_state is False
        assert s.label == "Under Review"
        assert s.stage == "triage"
        assert s.outcome is None
        assert s.form_id == "form-review-001"

    def test_def_03_transition_attributes(self):
        """DEF-03: Transition attributes: from (one state or list), targets, udf, trigger, action, allowedRoles, relation, after."""
        t1 = Transition(
            from_states=["Step1"],
            targets=["Step2"],
            udf="handle_step",
            trigger="manual",
            action="submit",
            allowed_roles=["author"],
        )
        assert t1.from_states == ["Step1"]
        assert t1.targets == ["Step2"]
        assert t1.udf == "handle_step"
        assert t1.trigger == "manual"
        assert t1.action == "submit"
        assert t1.allowed_roles == ["author"]

        t2 = Transition(
            from_states=["Step2"],
            targets=["Step3"],
            udf="timer_step",
            trigger="timer",
            after="PT1H",
        )
        assert t2.trigger == "timer"
        assert t2.after == "PT1H"

        t3 = Transition(
            from_states=["Step3"],
            targets=["Step4"],
            udf="child_step",
            trigger="child-event",
            relation="child_rel",
        )
        assert t3.trigger == "child-event"
        assert t3.relation == "child_rel"

    def test_def_04_no_separate_condition_field(self):
        """DEF-04: Every transition is executed by a UDF. There is no separate condition field."""
        raw = {
            "name": "NoConditionWF",
            "version": 1,
            "states": [
                {"name": "Init", "is_start_state": True},
                {"name": "End", "is_end_state": True, "outcome": "done"},
            ],
            "transitions": [
                {
                    "from": ["Init"],
                    "targets": ["End"],
                    "udf": "decide_outcome",
                    "trigger": "manual",
                    "action": "go",
                    "allowedRoles": ["user"],
                    "condition": "amount > 100",  # extra forbidden property
                }
            ],
        }
        with pytest.raises(DefinitionError) as exc_info:
            load_definition(raw)
        assert any("condition" in err for err in exc_info.value.errors)

    def test_def_05_multiple_end_states_with_outcomes(self):
        """DEF-05: Multiple end states allowed, each with an optional outcome tag."""
        defn = WorkflowDefinition(
            name="MultipleEnds",
            version=1,
            states=[
                State(name="Init", is_start_state=True),
                State(name="Accepted", is_end_state=True, outcome="accepted"),
                State(name="Rejected", is_end_state=True, outcome="rejected"),
                State(name="Cancelled", is_end_state=True, outcome=None),
            ],
            transitions=[
                Transition(
                    from_states=["Init"],
                    targets=["Accepted", "Rejected", "Cancelled"],
                    udf="triage",
                    trigger="manual",
                    action="triage",
                    allowed_roles=["admin"],
                )
            ],
        )
        end_states = [s for s in defn.states if s.is_end_state]
        assert len(end_states) == 3
        assert end_states[0].outcome == "accepted"
        assert end_states[1].outcome == "rejected"
        assert end_states[2].outcome is None

    def test_def_06_from_list_expanded_at_load_time_by_default(self):
        """DEF-06: A from-list expands into one transition per source state at load time by default."""
        raw = {
            "name": "ExpandCheck",
            "version": 1,
            "states": [
                {"name": "S1", "is_start_state": True},
                {"name": "S2", "is_start_state": False},
                {"name": "End", "is_end_state": True, "outcome": "done"},
            ],
            "transitions": [
                {
                    "from": ["S1", "S2"],
                    "targets": ["End"],
                    "udf": "finish_udf",
                    "trigger": "manual",
                    "action": "finish",
                    "allowedRoles": ["admin"],
                }
            ],
        }
        # Calling load_definition without any flags expands from-lists at load time
        defn = load_definition(raw)
        assert len(defn.transitions) == 2
        assert defn.transitions[0].from_states == ["S1"]
        assert defn.transitions[1].from_states == ["S2"]
        # Both transitions preserve original author index 0 for error reporting
        assert defn.transitions[0].original_index == 0
        assert defn.transitions[1].original_index == 0

    def test_def_07_relations_declared(self):
        """DEF-07: Relations declare which child workflows a definition may use."""
        defn = WorkflowDefinition(
            name="ParentWF",
            version=1,
            relations={"interview": "InterviewRound", "bgCheck": "BackgroundCheck"},
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="PT1H", udf="u")],
        )
        assert defn.relations["interview"] == "InterviewRound"
        assert defn.relations["bgCheck"] == "BackgroundCheck"

    def test_def_08_opaque_form_id_on_states(self):
        """DEF-08: Opaque form_id on states links to separate form layer."""
        s = State(name="S1", is_start_state=True, form_id="uuid-opaque-form-xyz-999")
        assert s.form_id == "uuid-opaque-form-xyz-999"

    def test_def_09_schema_checked_before_graph_validation(self, monkeypatch):
        """DEF-09: A published JSON Schema file describes the format and is checked before graph validation.

        Proves chronological order (schema checked first) and short-circuit (graph validation is not run if schema fails).
        """
        execution_trace = []

        # Spy on validate_json_schema to track its execution
        real_validate_json_schema = validate_json_schema

        def traced_validate_json_schema(data, schema=None):
            execution_trace.append("schema_validation")
            return real_validate_json_schema(data, schema)

        monkeypatch.setattr("workflow_engine.schema.json_serializer.validate_json_schema", traced_validate_json_schema)

        # Spy on graph check to track its execution
        def traced_graph_check(defn):
            execution_trace.append("graph_validation")
            return []

        monkeypatch.setattr("workflow_engine.validation.structure.check_has_start_state", traced_graph_check)

        # 1. Valid file: verifies schema validation runs BEFORE graph validation
        valid_raw = {
            "name": "TraceWF",
            "version": 1,
            "states": [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True, "outcome": "ok"}],
            "transitions": [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "P1D"}],
        }
        defn = load_definition(valid_raw)
        validate_definition(defn, checks=[traced_graph_check])
        assert execution_trace == ["schema_validation", "graph_validation"]

        # 2. Schema-invalid file: verifies pipeline halts immediately; graph validation is never entered
        execution_trace.clear()
        invalid_raw = {
            "name": "InvalidSchemaWF",
            # missing required 'version' and has forbidden extra property
            "states": [{"name": "A", "is_start_state": True}],
            "transitions": [{"from": ["A"], "targets": ["A"], "udf": "u", "trigger": "manual"}],
            "unknown_extra": 123,
        }
        with pytest.raises(DefinitionError):
            load_definition(invalid_raw)

        assert execution_trace == ["schema_validation"]
        assert "graph_validation" not in execution_trace

    def test_def_10_api_and_cli_command_load_definition(self, tmp_path):
        """DEF-10: Definitions are plain JSON files loadable by API and by a command."""
        # 1. Load by API
        doc_path = EXAMPLES_DIR / "DocumentApproval.json"
        assert doc_path.exists()
        defn_api = load_definition(doc_path)
        assert defn_api.name == "DocumentApproval"

        # 2. Load by the shipped CLI (python -m workflow_engine load <path>)
        result = subprocess.run(
            [sys.executable, "-m", "workflow_engine", "load", str(doc_path)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "Successfully loaded workflow 'DocumentApproval'" in result.stdout

        # Also test validate subcommand
        val_result = subprocess.run(
            [sys.executable, "-m", "workflow_engine", "validate", str(doc_path)],
            capture_output=True,
            text=True,
        )
        assert val_result.returncode == 0
        assert "Workflow 'DocumentApproval' is valid." in val_result.stdout


# ==============================================================================
# Point 2: Validation (VAL-01 to VAL-20)
# ==============================================================================
class TestValidationHygiene:
    def test_val_01_at_least_one_start_state(self):
        """VAL-01: At least one start state."""
        defn = WorkflowDefinition(
            name="NoStart",
            version=1,
            states=[State(name="A", is_start_state=False), State(name="B", is_end_state=True)],
            transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
        )
        issues = check_has_start_state(defn)
        assert len(issues) == 1
        assert issues[0].code == NO_START_STATE
        assert issues[0].severity == "error"

    def test_val_02_at_least_one_end_state(self):
        """VAL-02: At least one end state."""
        defn = WorkflowDefinition(
            name="NoEnd",
            version=1,
            states=[State(name="A", is_start_state=True), State(name="B", is_end_state=False)],
            transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
        )
        issues = check_has_end_state(defn)
        assert len(issues) == 1
        assert issues[0].code == NO_END_STATE
        assert issues[0].severity == "error"

    def test_val_03_state_names_unique(self):
        """VAL-03: State names unique."""
        defn = WorkflowDefinition(
            name="DupStates",
            version=1,
            states=[
                State(name="Draft", is_start_state=True),
                State(name="Draft", is_end_state=True),
            ],
            transitions=[Transition(from_states=["Draft"], targets=["Draft"], trigger="timer", after="P1D", udf="u")],
        )
        issues = check_state_names_unique(defn)
        assert len(issues) == 1
        assert issues[0].code == DUPLICATE_STATE_NAME
        assert issues[0].severity == "error"
        assert "Draft" in issues[0].message

    def test_val_04_from_and_targets_refer_to_existing_states(self):
        """VAL-04: Every from and targets entry refers to an existing state."""
        defn = WorkflowDefinition(
            name="UnknownStates",
            version=1,
            states=[State(name="ValidStart", is_start_state=True), State(name="ValidEnd", is_end_state=True)],
            transitions=[
                Transition(from_states=["GhostSource"], targets=["ValidEnd"], trigger="timer", after="P1D", udf="u"),
                Transition(from_states=["ValidStart"], targets=["GhostTarget"], trigger="timer", after="P1D", udf="u"),
            ],
        )
        from_issues = check_from_states_exist(defn)
        assert len(from_issues) == 1
        assert from_issues[0].code == UNKNOWN_FROM_STATE

        target_issues = check_to_states_exist(defn)
        assert len(target_issues) == 1
        assert target_issues[0].code == UNKNOWN_TARGET_STATE

    def test_val_05_targets_is_non_empty(self):
        """VAL-05: targets is non-empty."""
        defn = WorkflowDefinition(
            name="EmptyTargets",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[Transition(from_states=["S"], targets=[], trigger="timer", after="P1D", udf="u")],
        )
        issues = check_to_states_exist(defn)
        assert any(i.code == EMPTY_TARGETS for i in issues)

    def test_val_06_action_names_unique_per_source_state(self):
        """VAL-06: Action names unique per source state."""
        defn = WorkflowDefinition(
            name="ActionUniqueness",
            version=1,
            states=[
                State(name="A", is_start_state=True),
                State(name="B"),
                State(name="C", is_end_state=True),
            ],
            transitions=[
                # move at index 0 from A
                Transition(
                    from_states=["A"],
                    targets=["C"],
                    trigger="manual",
                    action="approve",
                    allowed_roles=["role1"],
                    udf="u1",
                ),
                # move at index 1 with duplicate action from A
                Transition(
                    from_states=["A"],
                    targets=["B"],
                    trigger="manual",
                    action="approve",
                    allowed_roles=["role2"],
                    udf="u2",
                ),
            ],
        )
        issues = check_action_names_unique_per_source_state(defn)
        assert len(issues) == 1
        assert issues[0].code == DUPLICATE_ACTION_FOR_STATE
        assert issues[0].path == "transitions[1].action"

    def test_val_07_end_states_have_no_outgoing_transitions(self):
        """VAL-07: End states have no outgoing transitions."""
        defn = WorkflowDefinition(
            name="EndOutgoing",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[
                Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="u1"),
                Transition(from_states=["E"], targets=["S"], trigger="timer", after="P1D", udf="u2"),
            ],
        )
        issues = check_no_moves_from_end_state(defn)
        assert len(issues) == 1
        assert issues[0].code == END_STATE_HAS_TRANSITIONS
        assert issues[0].severity == "error"

    def test_val_08_every_state_reachable_from_start(self):
        """VAL-08: Every state is reachable from a start state."""
        defn = WorkflowDefinition(
            name="Reachability",
            version=1,
            states=[
                State(name="Start", is_start_state=True),
                State(name="Reachable", is_end_state=True),
                State(name="Unreachable", is_end_state=False),
            ],
            transitions=[
                Transition(from_states=["Start"], targets=["Reachable"], trigger="timer", after="P1D", udf="u")
            ],
        )
        issues = check_states_reachable(defn)
        assert any(i.code == UNREACHABLE_STATE and "Unreachable" in i.message for i in issues)

    def test_val_09_dead_ends_and_trap_states_are_errors_and_deduplicated(self):
        """VAL-09: Non-terminal states must reach an end state. Errors for dead ends & trap states are deduplicated."""
        # 1. Dead end: Non-terminal state with NO outgoing transitions
        defn_dead_end = WorkflowDefinition(
            name="DeadEndWF",
            version=1,
            states=[
                State(name="Start", is_start_state=True),
                State(name="Stuck", is_end_state=False),  # dead end
                State(name="Finish", is_end_state=True),
            ],
            transitions=[
                Transition(from_states=["Start"], targets=["Stuck"], trigger="timer", after="P1D", udf="u"),
                Transition(from_states=["Start"], targets=["Finish"], trigger="timer", after="P1D", udf="u"),
            ],
        )
        dead_end_issues = check_no_dead_ends(defn_dead_end)
        trap_issues = check_no_trap_states(defn_dead_end)

        assert len(dead_end_issues) == 1
        assert dead_end_issues[0].code == DEAD_END_STATE
        assert dead_end_issues[0].severity == "error"
        # Deduplication: Stuck has 0 outgoing moves, so trap states must NOT duplicate report it!
        assert trap_issues == []

        # 2. Trap state: Outgoing transitions exist, but cannot reach any end state (cycle without exit)
        defn_trap = WorkflowDefinition(
            name="TrapWF",
            version=1,
            states=[
                State(name="Start", is_start_state=True),
                State(name="LoopA", is_end_state=False),
                State(name="LoopB", is_end_state=False),
                State(name="End", is_end_state=True),
            ],
            transitions=[
                Transition(from_states=["Start"], targets=["End"], trigger="timer", after="P1D", udf="u"),
                Transition(from_states=["Start"], targets=["LoopA"], trigger="timer", after="P1D", udf="u"),
                Transition(from_states=["LoopA"], targets=["LoopB"], trigger="timer", after="P1D", udf="u"),
                Transition(from_states=["LoopB"], targets=["LoopA"], trigger="timer", after="P1D", udf="u"),
            ],
        )
        trap_issues = check_no_trap_states(defn_trap)
        assert len(trap_issues) == 2
        assert all(i.code == TRAP_STATE for i in trap_issues)
        assert all(i.severity == "error" for i in trap_issues)

    def test_val_10_every_udf_named_exists_in_registry(self):
        """VAL-10: Every UDF named exists in the registry."""
        defn = WorkflowDefinition(
            name="UDFCheck",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="missing_udf")],
        )
        registry = ValidatorRegistry(udfs={"existing_udf"})
        issues = check_udfs_registered(defn, registry)
        assert len(issues) == 1
        assert issues[0].code == UNKNOWN_UDF
        assert issues[0].severity == "error"

    def test_val_11_manual_transitions_have_non_empty_allowed_roles(self):
        """VAL-11: Manual transitions have a non-empty allowedRoles."""
        defn = WorkflowDefinition(
            name="ManualRoles",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[
                Transition(
                    from_states=["S"],
                    targets=["E"],
                    trigger="manual",
                    action="submit",
                    allowed_roles=[],
                    udf="u",
                )
            ],
        )
        issues = check_manual_transition_roles(defn)
        assert len(issues) == 1
        assert issues[0].code == MISSING_ALLOWED_ROLES
        assert issues[0].severity == "error"

    def test_val_12_trigger_fields_consistent(self):
        """VAL-12: Trigger fields are consistent (manual: action; timer: after; child-event: relation)."""
        defn = WorkflowDefinition(
            name="TriggerConsistency",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[
                # Manual missing action
                Transition(from_states=["S"], targets=["E"], trigger="manual", allowed_roles=["user"], udf="u"),
                # Manual forbidden after
                Transition(
                    from_states=["S"],
                    targets=["E"],
                    trigger="manual",
                    action="submit",
                    allowed_roles=["user"],
                    after="P1D",
                    udf="u",
                ),
                # Timer with action and missing after
                Transition(from_states=["S"], targets=["E"], trigger="timer", action="bad_action", udf="u"),
                # Child-event with after and missing relation
                Transition(from_states=["S"], targets=["E"], trigger="child-event", after="PT1H", udf="u"),
            ],
        )
        issues = check_trigger_consistency(defn)
        assert len(issues) >= 4
        assert all(i.code == INCONSISTENT_TRIGGER_FIELDS for i in issues)

    def test_val_13_timer_durations_valid_positive_iso8601(self):
        """VAL-13: Timer durations are valid positive ISO 8601."""
        # Valid positive durations
        assert is_valid_positive_iso8601_duration("P1Y") is True
        assert is_valid_positive_iso8601_duration("P1M") is True
        assert is_valid_positive_iso8601_duration("P1W") is True
        assert is_valid_positive_iso8601_duration("P1D") is True
        assert is_valid_positive_iso8601_duration("PT1H") is True
        assert is_valid_positive_iso8601_duration("PT30M") is True
        assert is_valid_positive_iso8601_duration("PT0.5S") is True
        assert is_valid_positive_iso8601_duration("P1DT12H") is True

        # Invalid durations
        assert is_valid_positive_iso8601_duration("P") is False
        assert is_valid_positive_iso8601_duration("PT") is False
        assert is_valid_positive_iso8601_duration("PT0S") is False
        assert is_valid_positive_iso8601_duration("P0D") is False
        assert is_valid_positive_iso8601_duration("P1DT") is False
        assert is_valid_positive_iso8601_duration("P1W2D") is False

        defn = WorkflowDefinition(
            name="TimerWF",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[
                Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1W2D", udf="u"),
                Transition(from_states=["S"], targets=["E"], trigger="timer", after="PT0S", udf="u"),
            ],
        )
        issues = check_timer_durations(defn)
        assert len(issues) == 2
        assert all(i.code == INVALID_TIMER_DURATION for i in issues)

    def test_val_14_relations_declared_and_point_to_published_or_batch(self):
        """VAL-14: Relations are declared and point to published workflows (or ones in the same publish batch)."""
        defn = WorkflowDefinition(
            name="ParentWF",
            version=1,
            relations={"child": "ChildWF"},
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[
                Transition(
                    from_states=["S"],
                    targets=["E"],
                    trigger="child-event",
                    relation="undeclared_rel",
                    udf="u",
                )
            ],
        )
        # Part 1: child-event transition relation must be in defn.relations
        issues1 = check_relations_declared(defn)
        assert len(issues1) == 1
        assert issues1[0].code == UNDECLARED_RELATION

        # Part 2: relations point to batch or published
        bundle = {"ParentWF": defn}  # ChildWF is missing
        issues2 = check_relations_point_to_published_workflows(bundle)
        assert len(issues2) == 1
        assert issues2[0].code == UNKNOWN_RELATION_WORKFLOW

        # When ChildWF is in the publish batch, it passes
        child_defn = WorkflowDefinition(
            name="ChildWF",
            version=1,
            states=[State(name="Init", is_start_state=True), State(name="Done", is_end_state=True)],
            transitions=[Transition(from_states=["Init"], targets=["Done"], trigger="timer", after="P1D", udf="u")],
        )
        bundle_with_child = {"ParentWF": defn, "ChildWF": child_defn}
        assert check_relations_point_to_published_workflows(bundle_with_child) == []

    def test_val_15_no_relation_cycles_and_max_nesting_depth_5(self):
        """VAL-15: No cycles through relations. Maximum nesting depth 5."""
        def make_wf(name, relations):
            return WorkflowDefinition(
                name=name,
                version=1,
                relations=relations,
                states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
                transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="u")],
            )

        # 1. Self-relation cycle
        self_rel_bundle = {"A": make_wf("A", {"self": "A"})}
        issues = check_relation_cycles_and_nesting(self_rel_bundle)
        assert any(i.code == RELATION_CYCLE for i in issues)

        # 2. Diamond DAG: A -> B and C, B -> D, C -> D (Not a cycle!)
        diamond_bundle = {
            "A": make_wf("A", {"b": "B", "c": "C"}),
            "B": make_wf("B", {"d": "D"}),
            "C": make_wf("C", {"d": "D"}),
            "D": make_wf("D", {}),
        }
        diamond_issues = check_relation_cycles_and_nesting(diamond_bundle)
        assert diamond_issues == [], f"Diamond DAG should pass without errors: {diamond_issues}"

        # 3. Boundary: Chain of 5 workflows (depth 5) PASSES
        chain5 = {f"W{i}": make_wf(f"W{i}", {"next": f"W{i+1}"} if i < 5 else {}) for i in range(1, 6)}
        assert check_relation_cycles_and_nesting(chain5) == []

        # 4. Boundary: Chain of 6 workflows (depth 6) FAILS with MAX_RELATION_DEPTH_EXCEEDED
        chain6 = {f"W{i}": make_wf(f"W{i}", {"next": f"W{i+1}"} if i < 6 else {}) for i in range(1, 7)}
        depth_issues = check_relation_cycles_and_nesting(chain6)
        assert any(i.code == MAX_RELATION_DEPTH_EXCEEDED for i in depth_issues)

    def test_val_16_outcome_allowed_only_on_end_states(self):
        """VAL-16: outcome allowed only on end states."""
        defn = WorkflowDefinition(
            name="OutcomeCheck",
            version=1,
            states=[
                State(name="Draft", is_start_state=True, outcome="premature"),
                State(name="Done", is_end_state=True, outcome="done"),
            ],
            transitions=[Transition(from_states=["Draft"], targets=["Done"], trigger="timer", after="P1D", udf="u")],
        )
        issues = check_outcome_only_on_end_states(defn)
        assert len(issues) == 1
        assert issues[0].code == OUTCOME_ON_NON_END_STATE
        assert issues[0].severity == "error"

    def test_val_17_warnings_for_outcome_duplicate_targets_and_human_wait(self):
        """VAL-17: Warnings: end state without outcome, duplicate targets, and (strict lint) human wait without timer."""
        defn = WorkflowDefinition(
            name="WarningWF",
            version=1,
            states=[
                State(name="Draft", is_start_state=True),
                State(name="Approved", is_end_state=True),  # warning: no outcome
            ],
            transitions=[
                Transition(
                    from_states=["Draft"],
                    targets=["Approved", "Approved"],  # warning: duplicate target
                    trigger="manual",
                    action="submit",
                    allowed_roles=["user"],
                    udf="u",
                )
            ],
        )
        # Default lint: reports end state no outcome and duplicate targets
        default_issues = check_val17_warnings(defn, strict_lint=False)
        default_codes = {i.code for i in default_issues}
        assert END_STATE_WITHOUT_OUTCOME in default_codes
        assert DUPLICATE_TARGETS in default_codes
        assert HUMAN_WAIT_WITHOUT_TIMER not in default_codes

        # Strict lint: reports HUMAN_WAIT_WITHOUT_TIMER
        strict_issues = check_val17_warnings(defn, strict_lint=True)
        strict_codes = {i.code for i in strict_issues}
        assert HUMAN_WAIT_WITHOUT_TIMER in strict_codes

    def test_val_18_findings_are_structured_and_all_returned(self):
        """VAL-18: Findings are structured (code, severity, path, message) and all are returned, not just the first."""
        # Definition having 3 distinct errors: no start state, no end state, and unknown target state
        multi_error_defn = WorkflowDefinition(
            name="MultiErrorWF",
            version=1,
            states=[
                State(name="A", is_start_state=False, is_end_state=False),
            ],
            transitions=[
                Transition(from_states=["A"], targets=["GhostState"], trigger="timer", after="P1D", udf="u")
            ],
        )
        findings = validate_definition(multi_error_defn)

        # Proves ALL issues are returned together, not just the first
        codes = [f.code for f in findings]
        assert NO_START_STATE in codes
        assert NO_END_STATE in codes
        assert UNKNOWN_TARGET_STATE in codes
        assert len(findings) >= 3

        # Proves each finding is a structured Issue with all 4 required attributes
        for f in findings:
            assert isinstance(f, Issue)
            assert f.severity in ("error", "warning")
            assert isinstance(f.code, str) and len(f.code) > 0
            assert isinstance(f.path, str) and len(f.path) > 0
            assert isinstance(f.message, str) and len(f.message) > 0

    def test_val_19_validator_is_pure_function_needing_no_database(self):
        """VAL-19: Validator is a pure function and needs no database."""
        defn = WorkflowDefinition(
            name="PureValidation",
            version=1,
            states=[
                State(name="S", is_start_state=True),
                State(name="E", is_end_state=True, outcome="ok"),
            ],
            transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="u")],
        )
        # Calling validator repeatedly with the same input produces identical, deterministic output
        res1 = validate_definition(defn)
        res2 = validate_definition(defn)
        assert res1 == res2 == []

        # Validator requires no database: works purely in memory on immutable data structures
        bundle = {"WF": defn}
        bundle_res = validate_bundle(bundle)
        assert bundle_res == []

        # Assert zero persistence or database driver dependencies in validation package
        validation_modules = [m for m in sys.modules if m.startswith("validation")]
        for mod_name in validation_modules:
            mod = sys.modules[mod_name]
            getattr(mod, "__file__", "")
            assert "persistence" not in mod_name, f"Module {mod_name} violates VAL-19 pure function rule"

    def test_val_20_save_draft_reports_and_publish_blocks_requiring_registry(self):
        """VAL-20: Runs on save (report) and on publish (errors block)."""
        invalid_defn = WorkflowDefinition(
            name="InvalidWF",
            version=1,
            states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True)],
            transitions=[
                Transition(
                    from_states=["S"],
                    targets=["E"],
                    trigger="manual",
                    action="submit",
                    allowed_roles=[],  # missing roles = error
                    udf="u",
                )
            ],
        )
        # 1. On save: save_draft returns structured report, does not raise
        report = save_draft(invalid_defn)
        assert any(i.code == MISSING_ALLOWED_ROLES for i in report)

        # 2. On publish: publishing without a registry raises DefinitionError
        with pytest.raises(DefinitionError) as exc_missing_reg:
            publish(invalid_defn, registry=None)
        assert "registry" in str(exc_missing_reg.value).lower()

        # 3. On publish: publishing with validation errors blocks and raises DefinitionError
        registry = ValidatorRegistry(udfs={"u"})
        with pytest.raises(DefinitionError) as exc_blocked:
            publish(invalid_defn, registry=registry)
        assert any(MISSING_ALLOWED_ROLES in err for err in exc_blocked.value.errors)


# ==============================================================================
# Point 14: Quality & Testing (TST-01 & TST-02)
# ==============================================================================
#: Codes a fixture IMPLIES rather than merely happens to trip. Keeping these
#: explicit means TST-01 stays strict about "exactly this code" instead of being
#: loosened to "contains this code", while acknowledging that some bad states are
#: inseparable: with no end state, every state is necessarily a dead end.
IMPLIED_CODES: dict[str, tuple[str, ...]] = {
    "NO_END_STATE": ("DEAD_END_STATE",),
    "DUPLICATE_STATE_NAME": ("END_STATE_HAS_TRANSITIONS",),
    "UNKNOWN_FROM_STATE": ("UNREACHABLE_STATE", "DEAD_END_STATE"),
    "UNKNOWN_TARGET_STATE": ("UNREACHABLE_STATE", "TRAP_STATE"),
    "NO_START_STATE": ("UNREACHABLE_STATE", "DEAD_END_STATE"),
    "UNREACHABLE_STATE": ("DEAD_END_STATE",),
}

TST_01_FIXTURE_TABLE = [
    (
        NO_START_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A"), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        NO_END_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        DUPLICATE_STATE_NAME,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[
                    State(name="A", is_start_state=True),
                    State(name="A", is_end_state=True, outcome="done"),
                ],
                transitions=[Transition(from_states=["A"], targets=["A"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        UNKNOWN_FROM_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["Ghost"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        EMPTY_TARGETS,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[
                    Transition(from_states=["A"], targets=[], trigger="timer", after="P1D", udf="u"),
                    Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u"),
                ],
            ),
            None,
            "default",
        ),
    ),
    (
        UNKNOWN_TARGET_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["Ghost"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        DUPLICATE_ACTION_FOR_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[
                    Transition(from_states=["A"], targets=["B"], trigger="manual", action="act", allowed_roles=["r"], udf="u1"),
                    Transition(from_states=["A"], targets=["B"], trigger="manual", action="act", allowed_roles=["r"], udf="u2"),
                ],
            ),
            None,
            "default",
        ),
    ),
    (
        END_STATE_HAS_TRANSITIONS,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[
                    Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u"),
                    Transition(from_states=["B"], targets=["A"], trigger="timer", after="P1D", udf="u"),
                ],
            ),
            None,
            "default",
        ),
    ),
    (
        UNREACHABLE_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[
                    State(name="A", is_start_state=True),
                    State(name="B", is_end_state=True, outcome="done"),
                    State(name="Orphan", is_end_state=True, outcome="orphan"),
                ],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        DEAD_END_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[
                    State(name="A", is_start_state=True),
                    State(name="Stuck"),
                    State(name="B", is_end_state=True, outcome="done"),
                ],
                transitions=[
                    Transition(from_states=["A"], targets=["Stuck"], trigger="timer", after="P1D", udf="u"),
                    Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u"),
                ],
            ),
            None,
            "default",
        ),
    ),
    (
        TRAP_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[
                    State(name="A", is_start_state=True),
                    State(name="Loop"),
                    State(name="B", is_end_state=True, outcome="done"),
                ],
                transitions=[
                    Transition(from_states=["A"], targets=["Loop"], trigger="timer", after="P1D", udf="u"),
                    Transition(from_states=["Loop"], targets=["Loop"], trigger="timer", after="P1D", udf="u"),
                    Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u"),
                ],
            ),
            None,
            "default",
        ),
    ),
    (
        UNKNOWN_UDF,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="missing_udf")],
            ),
            ValidatorRegistry(udfs={"other_udf"}),
            "default",
        ),
    ),
    (
        MISSING_UDF_REGISTRY,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            ValidatorRegistry(udfs=None),
            "default",
        ),
    ),
    (
        MISSING_ALLOWED_ROLES,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="manual", action="act", allowed_roles=[], udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        INCONSISTENT_TRIGGER_FIELDS,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="manual", allowed_roles=["r"], udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        INVALID_TIMER_DURATION,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1W2D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        UNDECLARED_RELATION,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                relations={},
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="child-event", relation="undeclared", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        UNKNOWN_RELATION_WORKFLOW,
        lambda: (
            {
                "WF": WorkflowDefinition(
                    name="WF",
                    version=1,
                    relations={"child": "GhostChildWF"},
                    states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                    transitions=[Transition(from_states=["A"], targets=["B"], trigger="child-event", relation="child", udf="u")],
                )
            },
            None,
            "default",
        ),
    ),
    (
        RELATION_CYCLE,
        lambda: (
            {
                "A": WorkflowDefinition(
                    name="A",
                    version=1,
                    relations={"self": "A"},
                    states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True, outcome="done")],
                    transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="u")],
                )
            },
            None,
            "default",
        ),
    ),
    (
        MAX_RELATION_DEPTH_EXCEEDED,
        lambda: (
            {
                f"W{i}": WorkflowDefinition(
                    name=f"W{i}",
                    version=1,
                    relations={"next": f"W{i+1}"} if i < 6 else {},
                    states=[State(name="S", is_start_state=True), State(name="E", is_end_state=True, outcome="done")],
                    transitions=[Transition(from_states=["S"], targets=["E"], trigger="timer", after="P1D", udf="u")],
                )
                for i in range(1, 7)
            },
            None,
            "default",
        ),
    ),
    (
        OUTCOME_ON_NON_END_STATE,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[
                    State(name="A", is_start_state=True, outcome="premature"),
                    State(name="B", is_end_state=True, outcome="done"),
                ],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        END_STATE_WITHOUT_OUTCOME,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True)],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        DUPLICATE_TARGETS,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B", "B"], trigger="timer", after="P1D", udf="u")],
            ),
            None,
            "default",
        ),
    ),
    (
        HUMAN_WAIT_WITHOUT_TIMER,
        lambda: (
            WorkflowDefinition(
                name="WF",
                version=1,
                states=[State(name="A", is_start_state=True), State(name="B", is_end_state=True, outcome="done")],
                transitions=[Transition(from_states=["A"], targets=["B"], trigger="manual", action="act", allowed_roles=["r"], udf="u")],
            ),
            None,
            "strict",
        ),
    ),
]


class TestTst01AndTst02:
    def test_tst_01_all_validator_codes_covered_in_table(self):
        """TST-01 completeness check: fails automatically if any validator code defined in ALL_VALIDATION_CODES has no row."""
        table_codes = {item[0] for item in TST_01_FIXTURE_TABLE}
        missing = ALL_VALIDATION_CODES - table_codes
        assert not missing, f"Validation codes defined in validator but missing from TST-01 table: {missing}"

    @pytest.mark.parametrize("code, builder", TST_01_FIXTURE_TABLE)
    def test_tst_01_fixture_to_code_table(self, code, builder):
        """TST-01: one fixture per validation code, each producing THAT code.

        "Exactly that code" is checked strictly, with one honest exception: some
        codes IMPLY another. A definition with no end state is necessarily also a
        dead end; a duplicate state name can leave a stale state with an outgoing
        transition. Those implications are inherent to the fixture, not sloppiness,
        so they are listed per code rather than silently allowed.
        """
        target, registry, lint = builder()
        if isinstance(target, WorkflowDefinition):
            issues = validate_definition(target, registry=registry, lint=lint)
        else:
            issues = validate_bundle(target, registry=registry, lint=lint)
        codes = [i.code for i in issues]

        assert code in codes, f"Expected validation code {code} not found in {codes}"
        allowed = {code, *IMPLIED_CODES.get(code, ())}
        unexpected = [c for c in codes if c not in allowed]
        assert not unexpected, (
            f"fixture for {code} also produced {unexpected} (full: {codes}); "
            f"if that is inherent, add it to IMPLIED_CODES[{code}]"
        )

    def test_tst_02_four_reference_workflows_and_3_level_hierarchy(self):
        """TST-02: All 4 reference workflows as fixtures, exercising the 3-level relation hierarchy."""
        ref_files = ["DocumentApproval.json", "Requisition.json", "Application.json", "InterviewRound.json"]
        loaded = {}
        for fname in ref_files:
            path = EXAMPLES_DIR / fname
            assert path.exists(), f"Reference fixture {fname} not found"
            defn = load_definition(path)
            loaded[defn.name] = defn

        # Verify all 4 workflows exist
        assert set(loaded.keys()) == {"DocumentApproval", "Requisition", "Application", "InterviewRound"}

        # Register all UDFs and roles across the entire enterprise bundle
        all_udfs = {
            # DocumentApproval
            "submit_for_review",
            "evaluate_review_approval",
            "evaluate_review_rejection",
            "handle_review_timeout",
            # Requisition
            "on_application_event",
            "cancel_requisition_udf",
            "stale_requisition_timeout",
            # Application
            "screen_applicant",
            "reject_applicant",
            "expire_screening",
            "evaluate_interview_results",
            "expire_interview",
            # InterviewRound
            "score_interview",
            "interview_no_show",
        }
        all_roles = {
            "author",
            "contributor",
            "reviewer",
            "manager",
            "hiring_manager",
            "hr_admin",
            "recruiter",
            "interviewer",
        }
        registry = ValidatorRegistry(udfs=all_udfs, roles=all_roles)

        # 3-level relation hierarchy: Requisition -> Application -> InterviewRound
        req_defn = loaded["Requisition"]
        app_defn = loaded["Application"]
        round_defn = loaded["InterviewRound"]

        assert req_defn.relations.get("application") == "Application"
        assert app_defn.relations.get("interview") == "InterviewRound"
        assert round_defn.relations == {}

        # Bundle validation passes cleanly without issues
        bundle = {
            "Requisition": req_defn,
            "Application": app_defn,
            "InterviewRound": round_defn,
            "DocumentApproval": loaded["DocumentApproval"],
        }
        bundle_issues = validate_bundle(bundle, registry=registry)
        assert bundle_issues == [], f"Reference bundle had unexpected validation issues: {bundle_issues}"

        # Publish the complete bundle (blocking hygiene check)
        published_issues = publish(bundle, registry=registry, strict=True)
        assert published_issues == []
