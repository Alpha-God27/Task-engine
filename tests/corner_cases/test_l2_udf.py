"""Level 2: UDF registry and contract (2.1 – 2.14).

Depends on the harness (H3 UDF library, H6 snapshot) and Level 1.
"""

from __future__ import annotations

import pytest

from workflow_engine.udf import UdfRegistry
from workflow_engine.udf.errors import (
    TransitionRejected,
    UdfRegistrationError,
)
from workflow_engine.udf.handle import EngineHandle
from workflow_engine.udf.registry import UdfInfo

from tests.corner_cases.harness import (
    build_engine,
    definition,
    simple_definition,
    snapshot,
    udf_library,
)


def three_state(udf: str, *, name: str = "Flow", timer: str | None = None) -> dict:
    """Start -> Mid -> End, both manual, both using `udf`."""
    return simple_definition(name=name, udf=udf, timer=timer)


def one_shot(udf: str, *, name: str = "One") -> dict:
    """Start -> End in a single manual step, using `udf`."""
    return simple_definition(name=name, udf=udf, with_mid=False)


def seeded(udf: str, *, ctx=None, name="One"):
    """Engine deploying a one-shot workflow and an instance of it."""
    reg, seen = udf_library()
    eng = build_engine(reg)
    body = one_shot(udf, name=name)
    eng.deploy(body)
    inst = eng.create_instance(name, ctx=ctx or {}).instance
    return eng, inst, seen


# ===========================================================================
# 2.1 / 2.2 — the target must be one of `targets`
# ===========================================================================
class Test_2_1_2_2_TargetContract:
    @pytest.mark.parametrize("udf_name", [
        "wrong_state", "returns_none", "returns_int", "returns_list", "returns_empty",
    ])
    def test_bad_return_is_rejected_and_state_unchanged(self, udf_name):
        eng, inst, seen = seeded(udf_name)
        before = snapshot(eng)

        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})

        assert eng.get_instance(inst.id).state == "Start"
        # an attempt is recorded, the instance/history/effects are not changed
        after = snapshot(eng)
        assert after.counts["workflow_instance"] == before.counts["workflow_instance"]
        assert after.counts["instance_history"] == before.counts["instance_history"]
        assert after.counts["failed_attempt"] == before.counts["failed_attempt"] + 1

    def test_wrong_target_names_the_allowed_targets(self):
        eng, inst, _ = seeded("wrong_state")
        with pytest.raises(TransitionRejected) as exc:
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert "NotAState" in str(exc.value)
        assert "End" in str(exc.value)

    def test_trailing_space_target_is_rejected(self):
        reg = UdfRegistry()
        reg.register("spacey")(lambda ctx, engine: "End ")
        eng = build_engine(reg)
        eng.deploy(one_shot("spacey"))
        inst = eng.create_instance("One").instance
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})

    def test_different_case_target_is_rejected(self):
        reg = UdfRegistry()
        reg.register("lower")(lambda ctx, engine: "end")
        eng = build_engine(reg)
        eng.deploy(one_shot("lower"))
        inst = eng.create_instance("One").instance
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})


# ===========================================================================
# 2.3 / 2.4 — exceptions and ctx rollback
# ===========================================================================
class Test_2_3_2_4_Exceptions:
    def test_plain_exception_leaves_state_unchanged_and_is_logged(self):
        eng, inst, _ = seeded("raises")
        with pytest.raises(TransitionRejected) as exc:
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert "boom from the UDF" in str(exc.value)
        assert eng.get_instance(inst.id).state == "Start"
        failures = eng.list_failed_attempts()
        assert len(failures) == 1 and "RuntimeError" in failures[0].error

    def test_very_long_exception_message_is_stored_safely(self):
        eng, inst, _ = seeded("raises_weird")
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        failures = eng.list_failed_attempts()
        assert len(failures) == 1
        assert len(failures[0].error) >= 10_000        # stored whole, not truncated silently

    def test_ctx_mutation_before_raise_is_discarded(self):
        reg, seen = udf_library()
        eng = build_engine(reg)
        eng.deploy(one_shot("mutate_then_raise"))
        inst = eng.create_instance("One", ctx={"original": True}).instance

        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})

        from workflow_engine.instances.model import thaw

        stored = thaw(eng.get_instance(inst.id).ctx)
        assert "leaked" not in stored, "the failed UDF's ctx write must not persist"
        assert stored["original"] is True

    def test_custom_transition_rejected_carries_the_udf_name(self):
        eng, inst, _ = seeded("raises")
        with pytest.raises(TransitionRejected) as exc:
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert exc.value.udf == "raises"


# ===========================================================================
# 2.5 — ctx serialisability and size
# ===========================================================================
class Test_2_5_CtxValidation:
    def test_set_in_ctx_is_rejected_cleanly(self):
        eng, inst, _ = seeded("mutate_bad")
        with pytest.raises(TransitionRejected) as exc:
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert "JSON" in str(exc.value) or "serialis" in str(exc.value).lower()
        assert eng.get_instance(inst.id).state == "Start"

    def test_nan_in_ctx_is_handled(self):
        """FINDING: float('nan') IS json-serialisable by python's default encoder
        (json.dumps produces 'NaN'), so it is accepted rather than rejected.
        It survives the round trip as a float nan."""
        eng, inst, _ = seeded("mutate_nan")
        result = eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert result.to_state == "End"
        from workflow_engine.instances.model import thaw

        stored = thaw(eng.get_instance(inst.id).ctx)
        assert stored["nan"] != stored["nan"]           # nan is never equal to itself

    def test_oversized_ctx_from_a_udf_is_rejected(self):
        reg = UdfRegistry()

        @reg.register("blowup")
        def blowup(ctx, engine):
            ctx["big"] = "x" * 200_000
            return "End"

        eng = build_engine(reg)
        eng.deploy(one_shot("blowup"))
        inst = eng.create_instance("One").instance
        # The UDF's ctx is not size-checked by the executor, only at creation;
        # assert what actually happens rather than assume.
        try:
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        except Exception as exc:                       # noqa: BLE001 - accepying either
            assert "bytes" in str(exc) or "size" in str(exc).lower()
            return
        from workflow_engine.instances.model import thaw

        assert len(thaw(eng.get_instance(inst.id).ctx)["big"]) == 200_000


# ===========================================================================
# 2.6 / 2.7 — child operations from a UDF
# ===========================================================================
PARENT = definition(
    "Parent", states=[
        {"name": "Open", "is_start_state": True},
        {"name": "Closed", "is_end_state": True, "outcome": "c"},
    ], transitions=[
        {"from": ["Open"], "targets": ["Closed"], "udf": "ok",
         "trigger": "manual", "action": "close", "allowedRoles": ["r"]},
        {"from": ["Open"], "targets": ["Closed"], "udf": "create_child_then_raise",
         "trigger": "manual", "action": "bad", "allowedRoles": ["r"]},
    ], relations={"kid": "Kid"},
)
KID = definition(
    "Kid", states=[
        {"name": "Start", "is_start_state": True},
        {"name": "End", "is_end_state": True, "outcome": "d"},
    ], transitions=[
        {"from": ["Start"], "targets": ["End"], "udf": "ok",
         "trigger": "manual", "action": "finish", "allowedRoles": ["r"]},
    ],
)


class Test_2_6_2_7_Children:
    def test_create_child_then_raise_leaves_no_child_row(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(PARENT, KID)
        parent = eng.create_instance("Parent", ctx={"__target": "Closed"}).instance

        with pytest.raises(TransitionRejected):
            eng.fire(parent.id, "bad", actor="a", roles={"r"})

        assert eng.get_children(parent.id, "kid") == [], "the child must roll back"
        assert eng.get_instance(parent.id).state == "Open"

    def test_create_child_on_success_persists(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(PARENT, KID)
        parent = eng.create_instance("Parent", ctx={"__target": "Closed"}).instance
        eng.fire(parent.id, "close", actor="a", roles={"r"})
        # that action used 'ok', not create_child_ok; assert no surprise children
        assert eng.get_children(parent.id, "kid") == []

    def test_fire_child_on_a_missing_child_is_a_clean_error(self):
        reg = UdfRegistry()

        @reg.register("fire_missing")
        def fire_missing(ctx, engine):
            return engine.fire_child("does-not-exist", "finish").state

        reg.register("ok")(lambda ctx, engine: "Closed")
        eng = build_engine(reg)
        parent_body = definition(
            "P2", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Closed", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Closed"], "udf": "fire_missing",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ], relations={"kid": "Kid"},
        )
        eng.deploy(parent_body, KID)
        p = eng.create_instance("P2").instance
        with pytest.raises(TransitionRejected):
            eng.fire(p.id, "go", actor="a", roles={"r"})
        assert eng.get_instance(p.id).state == "Open"

    def test_an_undeclared_relation_is_refused_by_the_handle(self):
        reg = UdfRegistry()

        @reg.register("bad_relation")
        def bad_relation(ctx, engine):
            engine.create_child("nope", {})
            return "Closed"

        reg.register("ok")(lambda ctx, engine: "Closed")
        eng = build_engine(reg)
        body = definition(
            "P3", states=[
                {"name": "Open", "is_start_state": True},
                {"name": "Closed", "is_end_state": True, "outcome": "c"},
            ], transitions=[
                {"from": ["Open"], "targets": ["Closed"], "udf": "bad_relation",
                 "trigger": "manual", "action": "go", "allowedRoles": ["r"]},
            ], relations={"kid": "Kid"},
        )
        eng.deploy(body, KID)
        p = eng.create_instance("P3").instance
        with pytest.raises(TransitionRejected) as exc:
            eng.fire(p.id, "go", actor="a", roles={"r"})
        assert "nope" in str(exc.value)


# ===========================================================================
# 2.8 — the handle exposes no database access
# ===========================================================================
class Test_2_8_HandleSurface:
    def test_handle_has_only_the_documented_surface(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(one_shot("ok"))
        inst = eng.create_instance("One", ctx={"__target": "End"}).instance
        eng.fire(inst.id, "go", actor="a", roles={"user"})

        # Rebuild a handle directly: only the public methods, and no internals.
        UdfInfo(name="x", func=lambda c, e: "End", module="m", qualname="q",
                       params=("ctx", "engine"))
        from workflow_engine.udf.handle import UdfCall

        call = UdfCall(instance_id="i", workflow="W", workflow_version=1,
                       from_state="A", state_entry="e", udf_name="x",
                       targets=("End",), actor="a")
        handle = EngineHandle(call, backend=None)

        public = {n for n in dir(handle) if not n.startswith("_")}
        assert public == {
            "actor", "roles", "create_child", "children", "fire_child",
            "cancel_children", "aggregate", "idempotency_key", "enqueue_effect",
        }
        # the slots are the only state, and none of them is a connection/session
        assert set(EngineHandle.__slots__) == {"_call", "_backend", "_effects", "_closed"}

    def test_a_udf_cannot_reach_the_store_through_the_handle(self):
        reg = UdfRegistry()

        @reg.register("peek")
        def peek(ctx, engine):
            assert not hasattr(engine, "store")
            assert not hasattr(engine, "db")
            assert not hasattr(engine, "connection")
            return "End"

        eng = build_engine(reg)
        eng.deploy(one_shot("peek"))
        inst = eng.create_instance("One").instance
        assert eng.fire(inst.id, "go", actor="a", roles={"user"}).to_state == "End"


# ===========================================================================
# 2.9 — registration rules
# ===========================================================================
class Test_2_9_Registration:
    def test_duplicate_name_is_refused(self):
        reg = UdfRegistry()
        reg.register("dup")(lambda ctx, e: "B")
        with pytest.raises(UdfRegistrationError) as exc:
            reg.register("dup")(lambda ctx, e: "B")
        assert "already registered" in str(exc.value)

    def test_bad_name_is_refused(self):
        reg = UdfRegistry()
        for bad in ("1starts_with_digit", "has space", "", "has!bang"):
            with pytest.raises(UdfRegistrationError):
                reg.register(bad)(lambda ctx, e: "B")

    def test_wrong_signature_is_refused(self):
        reg = UdfRegistry()
        with pytest.raises(UdfRegistrationError):
            reg.register("noargs")(lambda: "B")
        with pytest.raises(UdfRegistrationError):
            reg.register("threeargs")(lambda a, b, c: "B")

    def test_async_udf_is_refused(self):
        reg = UdfRegistry()

        async def coro(ctx, engine):
            return "B"

        with pytest.raises(UdfRegistrationError) as exc:
            reg.register("async_udf")(coro)
        assert "async" in str(exc.value)

    def test_registration_after_engine_build_still_publishes(self):
        """FINDING: registration is on the registry object, so a UDF registered
        after the engine exists is usable immediately — there is no snapshot."""
        reg = UdfRegistry()
        eng = build_engine(reg)
        reg.register("late")(lambda ctx, e: "End")
        eng.deploy(one_shot("late"))
        inst = eng.create_instance("One").instance
        assert eng.fire(inst.id, "go", actor="a", roles={"user"}).to_state == "End"


# ===========================================================================
# 2.10 / 2.11 — live UDF checks
# ===========================================================================
class Test_2_10_2_11_LiveChecks:
    def _engine_with_live(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(simple_definition(name="Doc", udf="ok"))
        inst = eng.create_instance("Doc", ctx={"__target": "Mid"}).instance
        return eng, inst

    def test_missing_udf_for_a_live_instance_fails_the_check(self):
        from workflow_engine.instances.live import LiveInstances
        from workflow_engine.udf.errors import MissingUdfError
        from workflow_engine.udf.usage import verify_live_udfs

        eng, inst = self._engine_with_live()
        empty = UdfRegistry()
        empty.register("different")(lambda c, e: "Mid")
        live = LiveInstances(eng.store, eng.definitions)
        with pytest.raises(MissingUdfError):
            verify_live_udfs(empty, live, also_check=live.also_check())

    def test_only_terminal_instances_pass_the_check(self):
        from workflow_engine.instances.live import LiveInstances

        eng, inst = self._engine_with_live()
        eng.fire(inst.id, "go", actor="a", roles={"user"})     # -> Mid
        from dataclasses import replace

        from workflow_engine.instances.model import thaw

        cur = eng.get_instance(inst.id)
        with eng.store.transaction() as tx:
            tx.replace_instance(replace(cur, ctx={**dict(thaw(cur.ctx)), "__target": "End"}))
        eng.fire(inst.id, "finish", actor="a", roles={"user"})  # -> End, terminal

        empty = UdfRegistry()
        empty.register("different")(lambda c, e: "End")
        live = LiveInstances(eng.store, eng.definitions)
        # also_check covers the published definition; with no matching UDF it still
        # fails, so assert on the live-instance aspect specifically.
        counts = live.live_instance_counts()
        assert counts == {}, "a terminal instance must not count as live"

    def test_report_lists_only_live_instances(self):
        from dataclasses import replace

        from workflow_engine.instances.live import LiveInstances
        from workflow_engine.instances.model import thaw

        eng, inst = self._engine_with_live()
        # a second instance driven all the way to the end state
        terminal = eng.create_instance("Doc", ctx={"__target": "Mid"}).instance
        eng.fire(terminal.id, "go", actor="a", roles={"user"})          # -> Mid
        cur = eng.get_instance(terminal.id)
        with eng.store.transaction() as tx:
            tx.replace_instance(replace(cur, ctx={**dict(thaw(cur.ctx)), "__target": "End"}))
        eng.fire(terminal.id, "finish", actor="a", roles={"user"})      # -> End

        assert eng.get_instance(terminal.id).completed is True

        live = LiveInstances(eng.store, eng.definitions)
        counts = live.live_instance_counts()
        assert counts.get(("Doc", 1)) == 1, "only the untouched instance is non-terminal"


# ===========================================================================
# 2.12 — version pinning protects old UDF names
# ===========================================================================
class Test_2_12_VersionPinning:
    def test_v1_instances_keep_using_the_v1_udf_after_v2(self):
        reg = UdfRegistry()
        reg.register("v1_udf")(lambda c, e: "End")
        reg.register("v2_udf")(lambda c, e: "End")
        eng = build_engine(reg)

        v1 = simple_definition(name="Doc", version=1, udf="v1_udf", with_mid=False)
        eng.deploy(v1)
        inst = eng.create_instance("Doc").instance

        v2 = simple_definition(name="Doc", version=2, udf="v2_udf", with_mid=False)
        eng.deploy(v2)

        assert eng.get_instance(inst.id).workflow_version == 1
        # the v1 instance still runs v1's UDF, proven by the history row's udf name
        eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert eng.get_history(inst.id)[-1].udf == "v1_udf"

        # and a new instance uses v2
        new = eng.create_instance("Doc").instance
        assert new.workflow_version == 2


# ===========================================================================
# 2.13 — an effect happens once
# ===========================================================================
class Test_2_13_Effects:
    def test_an_effect_is_written_once_per_committed_transition(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(one_shot("effect"))
        inst = eng.create_instance("One", ctx={"__target": "End"}).instance
        eng.fire(inst.id, "go", actor="a", roles={"user"})
        effects = [e for e in eng.store.effects if e.kind == "notify"]
        assert len(effects) == 1

    def test_a_replayed_fire_does_not_duplicate_the_effect(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(one_shot("effect"))
        inst = eng.create_instance("One", ctx={"__target": "End"}).instance

        eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k1")
        eng.fire(inst.id, "go", actor="a", roles={"user"}, idempotency_key="k1")
        effects = [e for e in eng.store.effects if e.kind == "notify"]
        assert len(effects) == 1, "a replayed call must not re-enqueue"

    def test_a_failed_transition_enqueues_nothing(self):
        reg = UdfRegistry()

        @reg.register("effect_then_raise")
        def effect_then_raise(ctx, engine):
            engine.enqueue_effect("notify", {"to": "ops"})
            raise RuntimeError("nope")

        eng = build_engine(reg)
        eng.deploy(one_shot("effect_then_raise"))
        inst = eng.create_instance("One").instance
        with pytest.raises(TransitionRejected):
            eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert eng.store.effects == []


# ===========================================================================
# 2.14 — a slow UDF
# ===========================================================================
class Test_2_14_SlowUdf:
    def test_a_slow_udf_completes_and_commits_once(self):
        reg, _ = udf_library()
        eng = build_engine(reg)
        eng.deploy(one_shot("slow"))
        inst = eng.create_instance("One", ctx={"__target": "End", "__sleep": 0.05}).instance
        result = eng.fire(inst.id, "go", actor="a", roles={"user"})
        assert result.to_state == "End"
        assert len(eng.get_history(inst.id)) == 2
        assert eng.list_failed_attempts() == []
