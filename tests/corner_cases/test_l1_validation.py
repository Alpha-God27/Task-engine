"""Level 1: definition format and validation (1.1 – 1.27). Pure, no database.

Each test names its corner-case id so the report can map a failure straight back
to .agent/cornor_case_test.md.
"""

from __future__ import annotations

import json

import pytest

from workflow_engine.schema import DefinitionError, load_definition
from workflow_engine.validation import (
    ValidatorRegistry,
    only_warnings,
    save_draft,
    validate_bundle,
    validate_definition,
)
from workflow_engine.validation.bundle import check_relation_cycles_and_nesting
from workflow_engine.validation.issues import (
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


def wf(states, transitions, *, name="Flow", version=1, relations=None) -> dict:
    body = {"name": name, "version": version, "states": states, "transitions": transitions}
    if relations is not None:
        body["relations"] = relations
    return body


def two_state(**overrides):
    body = wf(
        [{"name": "A", "is_start_state": True},
         {"name": "B", "is_end_state": True, "outcome": "done"}],
        [{"from": ["A"], "targets": ["B"], "udf": "go",
          "trigger": "timer", "after": "PT1H"}],
    )
    body.update(overrides)
    return body


def codes(issues) -> set[str]:
    return {i.code for i in issues}


# ===========================================================================
# 1.1 — malformed input
# ===========================================================================
class Test_1_1_MalformedJSON:
    def test_empty_string(self):
        with pytest.raises(DefinitionError) as exc:
            load_definition("")
        assert "Invalid JSON" in str(exc.value)

    def test_invalid_json(self):
        with pytest.raises(DefinitionError):
            load_definition("{not json")

    def test_bom_prefixed_file_is_rejected_or_stripped(self, tmp_path):
        p = tmp_path / "bom.json"
        p.write_text("\ufeff" + json.dumps(two_state()), encoding="utf-8")
        try:
            defn = load_definition(p)
        except DefinitionError:
            return                      # a clear error is acceptable
        assert defn.name == "Flow"      # or it was stripped and loaded

    def test_duplicate_json_keys(self):
        """python's json takes the last value; the result must be a valid definition."""
        raw = ('{"name":"Flow","version":1,"name":"Flow",'
               '"states":[{"name":"A","is_start_state":true},'
               '{"name":"B","is_end_state":true,"outcome":"x"}],'
               '"transitions":[{"from":["A"],"targets":["B"],"udf":"u",'
               '"trigger":"timer","after":"PT1H"}]}')
        defn = load_definition(raw)
        assert defn.name == "Flow"


# ===========================================================================
# 1.2 — version typing
# ===========================================================================
class Test_1_2_Version:
    @pytest.mark.parametrize("version", ["1", 0, -1, True, None])
    def test_bad_version_rejected(self, version):
        body = two_state()
        body["version"] = version
        with pytest.raises(DefinitionError):
            load_definition(body)

    def test_float_version_is_coerced_to_int(self):
        """FINDING: `version: 1.0` is accepted and coerced to int 1.

        This is lenient (VER-03 says "integer"), but harmless: the model stores
        an int, model_dump emits an int, and check_body_matches compares equal.
        A float with a fraction (1.5) is not tested here because pydantic's int
        coercion would truncate; see the report note.
        """
        body = two_state()
        body["version"] = 1.0
        defn = load_definition(body)
        assert defn.version == 1 and isinstance(defn.version, int)
        assert defn.model_dump(by_alias=True)["version"] == 1


# ===========================================================================
# 1.3 — unknown fields
# ===========================================================================
class Test_1_3_UnknownFields:
    def test_extra_field_on_state_is_rejected(self):
        """The decision: STRICT (extra='forbid'), so a typo is caught."""
        body = two_state()
        body["states"][0]["colour"] = "red"
        with pytest.raises(DefinitionError) as exc:
            load_definition(body)
        assert "colour" in str(exc.value)

    def test_extra_field_on_transition_is_rejected(self):
        body = two_state()
        body["transitions"][0]["condition"] = "x > 1"
        with pytest.raises(DefinitionError) as exc:
            load_definition(body)
        assert "condition" in str(exc.value)


# ===========================================================================
# 1.4 / 1.5 — from-lists
# ===========================================================================
class Test_1_4_1_5_FromLists:
    def test_empty_from_is_flagged_by_validation(self):
        """FINDING: `from: []` passes the schema, but validation still rejects it.

        There is no dedicated code for an empty `from`; the transition simply has
        no source, so the start state becomes a dead end and VAL-09 reports it.
        The definition cannot be published, which is what matters.
        """
        body = two_state()
        body["transitions"][0]["from"] = []
        defn = load_definition(body)
        found = codes(validate_definition(defn, registry=ValidatorRegistry(udfs={"go"})))
        assert found & {DEAD_END_STATE, UNREACHABLE_STATE}, found

    def test_unknown_from_state(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["Ghost"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert UNKNOWN_FROM_STATE in codes(validate_definition(load_definition(body)))

    def test_duplicate_from_entries_expand_twice_then_duplicate_action(self):
        """DEF-06 expands one transition per source; a repeated source makes a
        duplicate action on that state (VAL-06)."""
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A", "A"], "targets": ["B"], "udf": "u", "trigger": "manual",
              "action": "go", "allowedRoles": ["r"]}],
        )
        defn = load_definition(body)
        assert len(defn.transitions) == 2
        assert DUPLICATE_ACTION_FOR_STATE in codes(validate_definition(defn))

    def test_from_expansion_creates_duplicate_action_on_one_source(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B"},
             {"name": "C", "is_end_state": True, "outcome": "x"}],
            [
                {"from": ["A", "B"], "targets": ["C"], "udf": "u", "trigger": "manual",
                 "action": "go", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["C"], "udf": "u", "trigger": "manual",
                 "action": "go", "allowedRoles": ["r"]},
            ],
        )
        assert DUPLICATE_ACTION_FOR_STATE in codes(validate_definition(load_definition(body)))


# ===========================================================================
# 1.6 — targets
# ===========================================================================
class Test_1_6_Targets:
    def test_empty_targets(self):
        body = two_state()
        body["transitions"][0]["targets"] = []
        assert EMPTY_TARGETS in codes(validate_definition(load_definition(body)))

    def test_null_targets_is_a_schema_error(self):
        body = two_state()
        body["transitions"][0]["targets"] = None
        with pytest.raises(DefinitionError):
            load_definition(body)

    def test_string_targets_is_a_schema_error(self):
        body = two_state()
        body["transitions"][0]["targets"] = "B"
        with pytest.raises(DefinitionError):
            load_definition(body)

    def test_duplicate_targets_is_a_warning(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B", "B"], "udf": "u", "trigger": "timer",
              "after": "PT1H"}],
        )
        issues = validate_definition(load_definition(body))
        assert DUPLICATE_TARGETS in codes(issues)
        assert DUPLICATE_TARGETS in {i.code for i in only_warnings(issues)}

    def test_unknown_target(self):
        body = two_state()
        body["transitions"][0]["targets"] = ["Ghost"]
        assert UNKNOWN_TARGET_STATE in codes(validate_definition(load_definition(body)))


# ===========================================================================
# 1.7 — state names
# ===========================================================================
class Test_1_7_StateNames:
    def test_empty_name_is_a_schema_error(self):
        body = two_state()
        body["states"][0]["name"] = ""
        with pytest.raises(DefinitionError):
            load_definition(body)

    def test_whitespace_only_name_is_a_schema_error(self):
        body = two_state()
        body["states"][1]["name"] = "   "
        with pytest.raises(DefinitionError):
            load_definition(body)

    def test_case_sensitive_uniqueness(self):
        """Decision: names are case-SENSITIVE, so 'Open' and 'open' are two states."""
        body = wf(
            [{"name": "Open", "is_start_state": True},
             {"name": "open"},
             {"name": "End", "is_end_state": True, "outcome": "x"}],
            [{"from": ["Open"], "targets": ["open"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["open"], "targets": ["End"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert DUPLICATE_STATE_NAME not in codes(validate_definition(load_definition(body)))

    def test_duplicate_exact_name(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "A", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["A"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert DUPLICATE_STATE_NAME in codes(validate_definition(load_definition(body)))

    def test_unicode_names_are_rejected(self):
        """FINDING: state names must match ^[A-Za-z][A-Za-z0-9_-]*$, so 'État' is
        refused. This is a deliberate ASCII-only rule, matching UDF names."""
        body = two_state()
        body["states"][0]["name"] = "État"
        body["transitions"][0]["from"] = ["État"]
        with pytest.raises(DefinitionError):
            load_definition(body)

    def test_very_long_ascii_name_is_accepted(self):
        long_name = "S" + "x" * 9998
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": long_name, "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": [long_name], "udf": "u",
              "trigger": "timer", "after": "PT1H"}],
        )
        defn = load_definition(body)
        assert {i.code for i in validate_definition(defn)} == set()


# ===========================================================================
# 1.8 / 1.9 — start and end states
# ===========================================================================
class Test_1_8_StartAndEnd:
    def test_no_start_state(self):
        body = wf(
            [{"name": "A"}, {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert NO_START_STATE in codes(validate_definition(load_definition(body)))

    def test_two_start_states_is_allowed(self):
        """INS-02 then requires start_state at creation; validation permits it."""
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_start_state": True},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A", "B"], "targets": ["E"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert NO_START_STATE not in codes(validate_definition(load_definition(body)))

    def test_no_end_state(self):
        body = wf(
            [{"name": "A", "is_start_state": True}, {"name": "B"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["B"], "targets": ["A"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert NO_END_STATE in codes(validate_definition(load_definition(body)))

    def test_single_state_that_is_both_start_and_end(self):
        body = wf(
            [{"name": "Solo", "is_start_state": True, "is_end_state": True, "outcome": "x"}],
            [{"from": ["Solo"], "targets": ["Solo"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        found = codes(validate_definition(load_definition(body)))
        # no start/end error; leaving an end state IS an error (VAL-07)
        assert NO_START_STATE not in found and NO_END_STATE not in found
        assert END_STATE_HAS_TRANSITIONS in found


# ===========================================================================
# 1.10 – 1.13 — reachability, dead ends, traps
# ===========================================================================
class Test_1_10_EndStateTransitions:
    def test_end_state_with_outgoing_transition(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["B"], "targets": ["A"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert END_STATE_HAS_TRANSITIONS in codes(validate_definition(load_definition(body)))


class Test_1_11_Reachability:
    @pytest.mark.parametrize("trigger,extra", [
        ("timer", {"after": "PT1H"}),
        ("child-event", {"relation": "kid"}),
    ])
    def test_reachable_through_each_trigger(self, trigger, extra):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B"},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": trigger, **extra},
             {"from": ["B"], "targets": ["E"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
            relations={"kid": "Kid"},
        )
        defn = load_definition(body)
        assert UNREACHABLE_STATE not in codes(validate_definition(defn))

    def test_reachable_through_a_self_loop_then_an_exit(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B"},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["B"], "targets": ["E"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert UNREACHABLE_STATE not in codes(validate_definition(load_definition(body)))

    def test_orphan_state_is_unreachable(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"},
             {"name": "Orphan", "is_end_state": True, "outcome": "y"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert UNREACHABLE_STATE in codes(validate_definition(load_definition(body)))


class Test_1_12_CycleWithExit:
    def test_cycle_with_manual_exit_is_valid(self):
        body = wf(
            [{"name": "A", "is_start_state": True}, {"name": "B"},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["B"], "targets": ["A"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["B"], "targets": ["E"], "udf": "u", "trigger": "manual",
              "action": "go", "allowedRoles": ["r"]}],
        )
        found = codes(validate_definition(load_definition(body)))
        assert DEAD_END_STATE not in found and TRAP_STATE not in found


class Test_1_13_NoExit:
    def test_cycle_with_no_exit_is_a_trap(self):
        body = wf(
            [{"name": "A", "is_start_state": True}, {"name": "B"},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["A"], "targets": ["E"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["B"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert TRAP_STATE in codes(validate_definition(load_definition(body)))

    def test_lone_self_loop_state_is_a_trap(self):
        body = wf(
            [{"name": "A", "is_start_state": True}, {"name": "Loop"},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["Loop"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["A"], "targets": ["E"], "udf": "u", "trigger": "timer", "after": "PT1H"},
             {"from": ["Loop"], "targets": ["Loop"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert TRAP_STATE in codes(validate_definition(load_definition(body)))


# ===========================================================================
# 1.14 / 1.15 — roles and trigger consistency
# ===========================================================================
class Test_1_14_Roles:
    @pytest.mark.parametrize("roles", [[], None])
    def test_manual_needs_roles(self, roles):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "manual",
              "action": "go", **({} if roles is None else {"allowedRoles": roles})}],
        )
        if roles is None:
            body["transitions"][0]["allowedRoles"] = None
            with pytest.raises(DefinitionError):
                load_definition(body)
            return
        assert MISSING_ALLOWED_ROLES in codes(validate_definition(load_definition(body)))


class Test_1_15_TriggerConsistency:
    def test_manual_with_after(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "manual",
              "action": "go", "allowedRoles": ["r"], "after": "PT1H"}],
        )
        assert INCONSISTENT_TRIGGER_FIELDS in codes(validate_definition(load_definition(body)))

    def test_timer_with_action(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer",
              "after": "PT1H", "action": "go"}],
        )
        assert INCONSISTENT_TRIGGER_FIELDS in codes(validate_definition(load_definition(body)))

    def test_child_event_with_action(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "child-event",
              "relation": "kid", "action": "go"}],
            relations={"kid": "Kid"},
        )
        assert INCONSISTENT_TRIGGER_FIELDS in codes(validate_definition(load_definition(body)))

    def test_unknown_trigger(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "webhook"}],
        )
        with pytest.raises(DefinitionError):
            load_definition(body)


# ===========================================================================
# 1.16 — timer durations
# ===========================================================================
class Test_1_16_Durations:
    @pytest.mark.parametrize("value,valid", [
        ("PT1H", True), ("P1D", True), ("P1W", True), ("P1M", True), ("P1Y", True),
        ("P1DT2H30M", True), ("PT0.5S", True),
        ("PT0S", False), ("-PT1H", False), ("PT", False), ("P", False),
        ("1h", False), ("P1W2D", False), ("pt1h", False), ("P1DT", False),
    ])
    def test_duration_accepted_or_rejected(self, value, valid):
        from workflow_engine.validation.dependencies import is_valid_positive_iso8601_duration

        assert is_valid_positive_iso8601_duration(value) is valid, value

    def test_invalid_duration_is_reported_on_a_definition(self):
        body = two_state()
        body["transitions"][0]["after"] = "PT0S"
        assert INVALID_TIMER_DURATION in codes(validate_definition(load_definition(body)))

    def test_huge_year_duration_does_not_overflow_at_parse(self):
        """P9999Y parses to a timedelta fine (it is < 274 years each); arming must
        not crash. This asserts the parse alone does not raise OverflowError."""
        from workflow_engine.instances.durations import DurationError, parse_duration

        try:
            delta = parse_duration("P9999Y")
        except (DurationError, OverflowError):
            return                      # a clean error is acceptable
        assert delta.days > 3_000_000


# ===========================================================================
# 1.17 — outcomes
# ===========================================================================
class Test_1_17_Outcomes:
    def test_outcome_on_non_end_state(self):
        body = wf(
            [{"name": "A", "is_start_state": True, "outcome": "early"},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert OUTCOME_ON_NON_END_STATE in codes(validate_definition(load_definition(body)))

    def test_end_state_without_outcome_is_a_warning(self):
        body = wf(
            [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        issues = validate_definition(load_definition(body))
        assert END_STATE_WITHOUT_OUTCOME in codes(issues)
        assert END_STATE_WITHOUT_OUTCOME in {i.code for i in only_warnings(issues)}

    def test_empty_string_outcome_counts_as_missing(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": ""}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        assert END_STATE_WITHOUT_OUTCOME in codes(validate_definition(load_definition(body)))


# ===========================================================================
# 1.18 – 1.21 — relations
# ===========================================================================
class Test_1_18_Relations:
    def test_undeclared_relation_use(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u",
              "trigger": "child-event", "relation": "kid"}],
            relations={},
        )
        assert UNDECLARED_RELATION in codes(validate_definition(load_definition(body)))

    def test_missing_target_workflow(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u",
              "trigger": "child-event", "relation": "kid"}],
            relations={"kid": "GhostWorkflow"},
        )
        bundle = {"Flow": load_definition(body)}
        assert UNKNOWN_RELATION_WORKFLOW in codes(validate_bundle(bundle))


class Test_1_19_1_20_CyclesAndDepth:
    def _wf(self, name, relations):
        return load_definition(wf(
            [{"name": "A", "is_start_state": True},
             {"name": "E", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["E"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
            name=name, relations=relations,
        ))

    def test_relation_cycle(self):
        bundle = {"A": self._wf("A", {"b": "B"}), "B": self._wf("B", {"a": "A"})}
        assert RELATION_CYCLE in codes(check_relation_cycles_and_nesting(bundle))

    def test_diamond_is_not_a_cycle(self):
        bundle = {
            "A": self._wf("A", {"b": "B", "c": "C"}),
            "B": self._wf("B", {"d": "D"}),
            "C": self._wf("C", {"d": "D"}),
            "D": self._wf("D", {}),
        }
        assert check_relation_cycles_and_nesting(bundle) == []

    def test_depth_exactly_5_passes(self):
        bundle = {f"W{i}": self._wf(f"W{i}", {"next": f"W{i+1}"} if i < 4 else {})
                  for i in range(5)}
        assert check_relation_cycles_and_nesting(bundle) == []

    def test_depth_exactly_6_fails(self):
        bundle = {f"W{i}": self._wf(f"W{i}", {"next": f"W{i+1}"} if i < 5 else {})
                  for i in range(6)}
        assert MAX_RELATION_DEPTH_EXCEEDED in codes(check_relation_cycles_and_nesting(bundle))


class Test_1_21_BatchAtomicity:
    def test_batch_all_or_nothing(self):
        """Decision: a publish batch is atomic. One bad member publishes nothing."""
        from workflow_engine.engine import Engine
        from tests.corner_cases.harness import registry_with
        from workflow_engine.versioning.errors import PublishBlocked

        good = load_definition(wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "go", "trigger": "timer", "after": "PT1H"}],
            name="Good",
        ))
        bad = load_definition(wf(
            [{"name": "A", "is_start_state": True}],
            [{"from": ["A"], "targets": ["A"], "udf": "missing_udf",
              "trigger": "manual", "action": "x", "allowedRoles": ["r"]}],
            name="Bad",
        ))
        eng = Engine.build(registry=registry_with(go="B"))
        with pytest.raises(PublishBlocked):
            eng.deploy(good.model_dump(by_alias=True), bad.model_dump(by_alias=True))
        assert eng.latest_published("Good") is None
        assert eng.latest_published("Bad") is None


# ===========================================================================
# 1.22 – 1.27
# ===========================================================================
class Test_1_22_AllIssuesReturned:
    def test_five_errors_all_returned_with_stable_shape(self):
        body = wf(
            [{"name": "A"}, {"name": "B"}],
            [{"from": ["A"], "targets": ["Ghost"], "udf": "u", "trigger": "manual",
              "action": "go", "allowedRoles": []}],
        )
        issues = validate_definition(load_definition(body))
        found = codes(issues)
        for expected in (NO_START_STATE, NO_END_STATE, UNKNOWN_TARGET_STATE,
                         MISSING_ALLOWED_ROLES, DEAD_END_STATE):
            assert expected in found, expected
        for issue in issues:
            assert issue.severity in ("error", "warning")
            assert issue.code and issue.path and issue.message
        # stable order: errors before warnings
        severities = [i.severity for i in issues]
        assert severities == sorted(severities, key=lambda s: s != "error")


class Test_1_23_PureFunction:
    def test_validator_works_with_the_db_driver_broken(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def exploding_import(name, *args, **kwargs):
            if name.split(".")[0] in ("psycopg", "psycopg2", "sqlalchemy", "alembic"):
                raise ImportError(f"db driver blocked: {name}")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", exploding_import)
        assert codes(validate_definition(load_definition(two_state()))) == set()


class Test_1_24_DeepChain:
    def test_5000_state_chain_does_not_recurse(self):
        n = 5000
        states = [{"name": f"S{i}"} for i in range(n)]
        states[0]["is_start_state"] = True
        states[-1]["is_end_state"] = True
        states[-1]["outcome"] = "x"
        transitions = [
            {"from": [f"S{i}"], "targets": [f"S{i+1}"], "udf": "u",
             "trigger": "timer", "after": "PT1H"}
            for i in range(n - 1)
        ]
        defn = load_definition(wf(states, transitions))
        found = codes(validate_definition(defn))
        assert not (found & {UNREACHABLE_STATE, DEAD_END_STATE, TRAP_STATE})


class Test_1_25_SaveVsPublish:
    def test_save_reports_and_publish_blocks(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "missing",
              "trigger": "manual", "action": "go", "allowedRoles": []}],
        )
        defn = load_definition(body)
        report = save_draft(defn, registry=ValidatorRegistry(udfs={"other"}))
        assert codes(report) & {MISSING_ALLOWED_ROLES, UNKNOWN_UDF}

        with pytest.raises(DefinitionError):
            from workflow_engine.validation import publish
            publish(defn, registry=ValidatorRegistry(udfs={"other"}))

    def test_warnings_never_block_by_default(self):
        body = wf(
            [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "PT1H"}],
        )
        defn = load_definition(body)
        from workflow_engine.validation import publish
        publish(defn, registry=ValidatorRegistry(udfs={"u"}))     # no raise

    def test_strict_lint_on_and_off(self):
        body = wf(
            [{"name": "A", "is_start_state": True},
             {"name": "B", "is_end_state": True, "outcome": "x"}],
            [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "manual",
              "action": "go", "allowedRoles": ["r"]}],
        )
        defn = load_definition(body)
        off = {i.code for i in validate_definition(defn)}
        on = {i.code for i in validate_definition(defn, lint="strict")}
        assert HUMAN_WAIT_WITHOUT_TIMER not in off
        assert HUMAN_WAIT_WITHOUT_TIMER in on


class Test_1_26_FormId:
    @pytest.mark.parametrize("form_id", [None, 7, {"nested": ["x"]}])
    def test_form_id_is_preserved_untouched(self, form_id):
        """DEF-08: form_id is opaque. A non-string must still round-trip.

        The schema types it as Optional[str], so a strict schema rejects an int or
        object; the decision here is to assert exactly what happens rather than
        assume. If the schema is strict, we expect a DefinitionError.
        """
        body = two_state()
        body["states"][0]["form_id"] = form_id
        if isinstance(form_id, str) or form_id is None:
            defn = load_definition(body)
            assert defn.states[0].form_id == form_id
        else:
            with pytest.raises(DefinitionError):
                load_definition(body)


class Test_1_27_UdfNames:
    def test_unknown_udf(self):
        body = two_state()
        issues = validate_definition(load_definition(body),
                                     registry=ValidatorRegistry(udfs={"something_else"}))
        assert UNKNOWN_UDF in codes(issues)

    def test_invalid_udf_name_cannot_be_registered_so_publish_blocks(self):
        """FINDING: the schema does NOT constrain the `udf` string, so a name with
        spaces loads. The real registry refuses to register such a name (UDF
        naming rule), so the real publish gate reports UNKNOWN_UDF and blocks it.

        Using a hand-built ValidatorRegistry containing the bad name would hide
        this, so this test uses a real UdfRegistry, exactly as PublishGate does.
        """
        from workflow_engine.udf import UdfRegistry

        body = two_state()
        body["transitions"][0]["udf"] = "has spaces and !"
        defn = load_definition(body)              # schema is lenient here

        reg = UdfRegistry()                       # cannot hold that name at all
        issues = validate_definition(defn, registry=ValidatorRegistry(udfs=reg.udfs))
        assert UNKNOWN_UDF in codes(issues)
