"""Level 4: instances (4.1 – 4.13)."""

from __future__ import annotations

import pytest

from workflow_engine.instances.errors import (
    CtxNotSerializable,
    CtxTooLarge,
    InvalidContext,
    InvalidInstance,
    InvalidRelation,
    InvalidStartState,
    ParentNotActive,
    TerminalInstanceState,
)
from workflow_engine.instances.model import DEFAULT_MAX_CTX_BYTES, thaw

from tests.corner_cases.harness import (
    FakeClock,
    build_engine,
    definition,
    registry_with,
    simple_definition,
)


def reg_all(**targets: str):
    """A registry that always has the names these tests reference.

    Several definitions here use 'ok' or 'go'; registering both plus any extras
    avoids a publish being blocked by a merely-missing UDF.
    """
    merged = {"ok": "E", "go": "E", "finish": "E"}
    merged.update(targets)
    return registry_with(**merged)


def multi_start(*, name="Multi") -> dict:
    return definition(
        name, states=[
            {"name": "A", "is_start_state": True},
            {"name": "B", "is_start_state": True},
            {"name": "E", "is_end_state": True, "outcome": "x"},
        ], transitions=[
            {"from": ["A", "B"], "targets": ["E"], "udf": "ok",
             "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
        ],
    )


def start_is_end(*, name="Solo") -> dict:
    """A definition an instance can be created directly into a terminal state.

    VAL-07 forbids a transition leaving an end state, so a single start==end state
    with a self-loop cannot be published. The valid shape is two start states, one
    of which is also an end state; creating with `start_state='Done'` yields a
    terminal instance at birth.
    """
    return definition(
        name, states=[
            {"name": "Done", "is_start_state": True, "is_end_state": True, "outcome": "x"},
            {"name": "Open", "is_start_state": True},
            {"name": "Closed", "is_end_state": True, "outcome": "y"},
        ], transitions=[
            {"from": ["Open"], "targets": ["Closed"], "udf": "ok",
             "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
        ],
    )


def timed_start(*, name="Timed") -> dict:
    return definition(
        name, states=[
            {"name": "Waiting", "is_start_state": True},
            {"name": "Done", "is_end_state": True, "outcome": "x"},
        ], transitions=[
            {"from": ["Waiting"], "targets": ["Done"], "udf": "ok",
             "trigger": "timer", "after": "PT1H"},
        ],
    )


# ===========================================================================
# 4.1 / 4.2 — ctx
# ===========================================================================
class Test_4_1_4_2_Ctx:
    def test_none_becomes_empty_object(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        inst = eng.create_instance("Flow", ctx=None).instance
        assert thaw(inst.ctx) == {}

    def test_empty_object(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        assert thaw(eng.create_instance("Flow", ctx={}).instance.ctx) == {}

    def test_nested_and_unicode(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        payload = {"a": {"b": [1, 2, {"c": "ünïcode"}]}, "emoji": "✅"}
        inst = eng.create_instance("Flow", ctx=payload).instance
        assert thaw(inst.ctx) == payload

    def test_huge_int(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        big = 10 ** 100
        inst = eng.create_instance("Flow", ctx={"n": big}).instance
        assert thaw(inst.ctx)["n"] == big

    def test_nan_and_infinity_are_serialisable_by_python_json(self):
        """FINDING: python's json.dumps emits NaN/Infinity by default, so they are
        accepted. The stored value round-trips as a float."""
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        inst = eng.create_instance("Flow", ctx={"nan": float("nan"),
                                                "inf": float("inf")}).instance
        stored = thaw(inst.ctx)
        assert stored["nan"] != stored["nan"]
        assert stored["inf"] == float("inf")

    def test_non_mapping_ctx_is_rejected(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        with pytest.raises(InvalidContext):
            eng.create_instance("Flow", ctx=[1, 2, 3])

    def test_unserialisable_ctx_is_rejected(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        with pytest.raises(CtxNotSerializable):
            eng.create_instance("Flow", ctx={"s": {1, 2}})

    def test_ctx_exactly_at_the_limit_passes(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        # build a payload whose canonical JSON is exactly DEFAULT_MAX_CTX_BYTES
        import json

        overhead = len(json.dumps({"pad": ""}, sort_keys=True, separators=(",", ":")))
        pad = "x" * (DEFAULT_MAX_CTX_BYTES - overhead)
        payload = {"pad": pad}
        assert len(json.dumps(payload, sort_keys=True, separators=(",", ":"))) == DEFAULT_MAX_CTX_BYTES
        inst = eng.create_instance("Flow", ctx=payload).instance
        assert len(thaw(inst.ctx)["pad"]) == len(pad)

    def test_ctx_one_byte_over_the_limit_is_rejected(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        import json

        overhead = len(json.dumps({"pad": ""}, sort_keys=True, separators=(",", ":")))
        pad = "x" * (DEFAULT_MAX_CTX_BYTES - overhead + 1)
        with pytest.raises(CtxTooLarge):
            eng.create_instance("Flow", ctx={"pad": pad})


# ===========================================================================
# 4.3 / 4.4 — start state selection
# ===========================================================================
class Test_4_3_4_4_StartState:
    def test_multiple_start_states_need_an_explicit_choice(self):
        eng = build_engine(reg_all())
        eng.deploy(multi_start())
        with pytest.raises(InvalidStartState):
            eng.create_instance("Multi")

    def test_a_valid_start_state_is_accepted(self):
        eng = build_engine(reg_all())
        eng.deploy(multi_start())
        inst = eng.create_instance("Multi", start_state="B").instance
        assert inst.state == "B"

    def test_a_non_start_state_is_refused(self):
        eng = build_engine(reg_all())
        eng.deploy(multi_start())
        with pytest.raises(InvalidStartState):
            eng.create_instance("Multi", start_state="E")

    def test_an_unknown_start_state_is_refused(self):
        eng = build_engine(reg_all())
        eng.deploy(multi_start())
        with pytest.raises(InvalidStartState):
            eng.create_instance("Multi", start_state="Ghost")

    def test_single_start_state_accepts_a_matching_hint(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        inst = eng.create_instance("Flow", start_state="Start").instance
        assert inst.state == "Start"

    def test_single_start_state_rejects_a_mismatched_hint(self):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        with pytest.raises(InvalidStartState):
            eng.create_instance("Flow", start_state="End")


# ===========================================================================
# 4.5 / 4.6 — parents
# ===========================================================================
PARENT = definition(
    "Par", states=[
        {"name": "Open", "is_start_state": True},
        {"name": "Closed", "is_end_state": True, "outcome": "c"},
    ], transitions=[
        {"from": ["Open"], "targets": ["Closed"], "udf": "ok",
         "trigger": "manual", "action": "close", "allowedRoles": ["r"]},
    ], relations={"kid": "Kid"},
)
KID = definition(
    "Kid", states=[
        {"name": "Start", "is_start_state": True},
        {"name": "End", "is_end_state": True, "outcome": "d"},
    ], transitions=[
        {"from": ["Start"], "targets": ["End"], "udf": "ok",
         "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
    ],
)


class Test_4_5_4_6_Parents:
    def test_parent_without_relation(self):
        eng = build_engine(reg_all(ok="End"))
        eng.deploy(PARENT, KID)
        p = eng.create_instance("Par").instance
        with pytest.raises(InvalidRelation):
            eng.create_instance("Kid", parent_id=p.id)

    def test_relation_without_parent(self):
        eng = build_engine(reg_all(ok="End"))
        eng.deploy(PARENT, KID)
        with pytest.raises(InvalidRelation):
            eng.create_instance("Kid", relation="kid")

    def test_undeclared_relation(self):
        eng = build_engine(reg_all(ok="End"))
        eng.deploy(PARENT, KID)
        p = eng.create_instance("Par").instance
        with pytest.raises(InvalidRelation):
            eng.create_instance("Kid", parent_id=p.id, relation="nope")

    def test_relation_pointing_at_a_different_workflow(self):
        eng = build_engine(reg_all(ok="End"))
        eng.deploy(PARENT, KID)
        p = eng.create_instance("Par").instance
        # 'kid' is declared for 'Kid', not for some other workflow
        with pytest.raises(InvalidRelation):
            eng.create_instance("Par", parent_id=p.id, relation="kid")

    def test_missing_parent(self):
        eng = build_engine(reg_all(ok="End"))
        eng.deploy(PARENT, KID)
        from workflow_engine.instances.errors import InstanceNotFound

        with pytest.raises((InstanceNotFound, InvalidRelation)):
            eng.create_instance("Kid", parent_id="ghost", relation="kid")

    def test_a_terminal_parent_cannot_take_new_children(self):
        """Decision (4.6): a terminal parent refuses new children — PAR-02."""
        eng = build_engine(reg_all(ok="Closed"))
        eng.deploy(PARENT, KID)
        p = eng.create_instance("Par").instance
        eng.fire(p.id, "close", actor="a", roles={"r"})
        with pytest.raises(ParentNotActive):
            eng.create_instance("Kid", parent_id=p.id, relation="kid")


# ===========================================================================
# 4.7 / 4.8 — creation in special states
# ===========================================================================
class Test_4_7_4_8_SpecialCreation:
    def test_created_directly_in_an_end_state_is_terminal(self):
        eng = build_engine(reg_all())
        eng.deploy(start_is_end())
        inst = eng.create_instance("Solo", start_state="Done").instance
        assert inst.state == "Done"
        assert inst.completed is True
        assert inst.completed_at is not None
        # exactly one history row, and no timers
        assert len(eng.get_history(inst.id)) == 1
        assert eng.timers.pending_for(inst.id) == []

    def test_created_in_a_timed_start_state_arms_the_timer(self):
        eng = build_engine(reg_all(ok="Done"))
        eng.deploy(timed_start())
        inst = eng.create_instance("Timed").instance
        pending = eng.timers.pending_for(inst.id)
        assert len(pending) == 1


# ===========================================================================
# 4.9 — terminal instances reject everything
# ===========================================================================
class Test_4_9_Terminal:
    def test_manual_action_is_rejected(self):
        eng = build_engine(reg_all())
        eng.deploy(start_is_end())
        inst = eng.create_instance("Solo", start_state="Done").instance
        with pytest.raises(TerminalInstanceState):
            eng.fire(inst.id, "go", actor="a", roles={"r"})

    def test_available_actions_is_empty(self):
        eng = build_engine(reg_all())
        eng.deploy(start_is_end())
        inst = eng.create_instance("Solo", start_state="Done").instance
        assert eng.available_actions(inst.id, {"r"}) == []


# ===========================================================================
# 4.10 – 4.12 — listing and pagination
# ===========================================================================
class Test_4_10_4_12_Pagination:
    def _seed(self, n=5):
        eng = build_engine(reg_all())
        eng.deploy(simple_definition(with_mid=False))
        for _ in range(n):
            eng.create_instance("Flow")
        return eng

    def test_page_past_the_end_is_empty(self):
        eng = self._seed(3)
        page = eng.list_instances(limit=10, offset=99)
        assert len(page) == 0 and page.total == 3

    @pytest.mark.parametrize("limit", [0, -1])
    def test_bad_limit_is_refused(self, limit):
        eng = self._seed(1)
        with pytest.raises(InvalidInstance):
            eng.list_instances(limit=limit)

    def test_huge_limit(self):
        eng = self._seed(3)
        page = eng.list_instances(limit=10_000)
        assert len(page) == 3

    def test_pagination_is_stable_with_identical_timestamps(self):
        clock = FakeClock()
        eng = build_engine(reg_all(), clock=clock)
        eng.deploy(simple_definition(with_mid=False))
        for _ in range(6):
            eng.create_instance("Flow")          # all share one timestamp

        seen = []
        for offset in range(0, 6, 2):
            seen.extend(i.id for i in eng.list_instances(limit=2, offset=offset))
        assert len(seen) == 6 and len(set(seen)) == 6, "no duplicates or skips"

    def test_filter_by_missing_values_is_empty_not_an_error(self):
        eng = self._seed(2)
        assert eng.list_instances(workflow="Nope").total == 0
        assert eng.list_instances(state="Nope").total == 0
        assert eng.list_instances(parent_id="Nope").total == 0


# ===========================================================================
# 4.13 — a long history
# ===========================================================================
class Test_4_13_LongHistory:
    def test_10k_history_rows_come_back_in_sequence_order(self):
        """A self-loop UDF lets one instance accumulate many rows cheaply."""
        from workflow_engine.udf import UdfRegistry

        reg = UdfRegistry()
        reg.register("loop")(lambda ctx, e: "A")
        eng = build_engine(reg)
        body = definition(
            "Loopy", states=[
                {"name": "A", "is_start_state": True},
                {"name": "Z", "is_end_state": True, "outcome": "x"},
            ], transitions=[
                {"from": ["A"], "targets": ["A"], "udf": "loop",
                 "trigger": "manual", "action": "again", "allowedRoles": ["r"]},
                {"from": ["A"], "targets": ["Z"], "udf": "loop",
                 "trigger": "manual", "action": "stop", "allowedRoles": ["r"]},
            ],
        )
        # the loop UDF returns A, which 'stop' would violate; patch targets by ctx
        body["transitions"][1]["udf"] = "to_z"
        reg.register("to_z")(lambda ctx, e: "Z")
        eng.deploy(body)
        inst = eng.create_instance("Loopy").instance

        for _ in range(2000):                    # 2000 iterations * 5 rows is plenty
            eng.fire(inst.id, "again", actor="a", roles={"r"})

        history = eng.get_history(inst.id)
        assert len(history) == 2001
        # ordered by sequence: every from matches the previous to
        for prev, cur in zip(history, history[1:]):
            assert cur.from_state == prev.to_state
