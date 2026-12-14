"""T-06 / SEC-05: masking is applied to stored snapshots, never to live ctx."""

from __future__ import annotations

import time

import pytest

from workflow_engine import Engine, UdfRegistry
from workflow_engine.instances.masking import Masker
from workflow_engine.testing import fixed_registry, make_definition


class TestMasker:
    def test_nested_wildcard_and_list_paths(self):
        masker = Masker(
            ["candidate.email", "payment.*.card", "items.*.ssn", "missing.path"]
        )
        source = {
            "candidate": {"email": "a@b.test", "name": "Asha"},
            "payment": {"card": {"card": "4111"}, "cash": {"card": "none"}},
            "items": [{"ssn": "111"}, {"ssn": "222"}, {"other": 1}],
            "keep": True,
        }
        masked = masker(source)

        assert masked["candidate"] == {"email": "***", "name": "Asha"}
        assert masked["payment"]["card"]["card"] == "***"
        assert masked["payment"]["cash"]["card"] == "***"
        assert [i.get("ssn") for i in masked["items"]] == ["***", "***", None]
        assert masked["keep"] is True
        # the input is untouched
        assert source["candidate"]["email"] == "a@b.test"

    def test_missing_path_is_a_no_op(self):
        source = {"a": 1}
        assert Masker(["nope.deep"])(source) == {"a": 1}

    def test_an_existing_none_becomes_the_marker(self):
        assert Masker(["a"])({"a": None})["a"] == "***"

    def test_marker_is_configurable(self):
        assert Masker(["a"], marker="[redacted]")({"a": "x"})["a"] == "[redacted]"

    def test_hash_mode_is_one_way_and_stable(self):
        first = Masker(["a"], hash_values=True)({"a": "secret"})["a"]
        second = Masker(["a"], hash_values=True)({"a": "secret"})["a"]
        other = Masker(["a"], hash_values=True)({"a": "different"})["a"]
        assert first == second
        assert first != other
        assert len(first) == 64

    def test_empty_patterns_are_a_no_op(self):
        source = {"a": "x"}
        assert Masker([])(source) is source

    def test_large_ctx_is_fast(self):
        payload = {"ssn": "s", "nested": {"email": "e"}, "filler": "x" * 60_000}
        started = time.perf_counter()
        Masker(["ssn", "nested.email"])(payload)
        assert time.perf_counter() - started < 1.0


class TestEngineMasking:
    def test_history_is_masked_but_live_ctx_is_not(self):
        reg = UdfRegistry()

        @reg.register("go")
        def go(ctx, engine):
            ctx["ssn"] = "updated-secret"
            return "Done"

        engine = Engine.build(
            registry=reg, mask_fields=("ssn", "candidate.email")
        )
        try:
            engine.deploy(make_definition("Masked"))
            inst = engine.create_instance(
                "Masked",
                ctx={
                    "ssn": "123-45-6789",
                    "candidate": {"email": "a@b.test"},
                    "keep": 7,
                },
            ).instance

            # live ctx is real
            assert inst.ctx["ssn"] == "123-45-6789"
            # the stored creation snapshot is masked
            created = engine.get_history(inst.id)[0]
            assert created.ctx["ssn"] == "***"
            assert created.ctx["candidate"]["email"] == "***"
            assert created.ctx["keep"] == 7

            engine.fire(inst.id, "go", actor="a", roles={"user"})

            # the UDF's edit is live, and its history row is masked
            assert engine.get_instance(inst.id).ctx["ssn"] == "updated-secret"
            moved = engine.get_history(inst.id)[-1]
            assert moved.ctx["ssn"] == "***"
        finally:
            engine.close()

    def test_failed_attempt_details_are_masked(self):
        reg = UdfRegistry()

        @reg.register("boom")
        def boom(ctx, engine):
            raise ValueError("no")

        engine = Engine.build(registry=reg, mask_fields=("targets",))
        try:
            engine.deploy(
                make_definition(
                    "Failing",
                    transitions=[{
                        "from": ["Start"], "targets": ["Done"], "udf": "boom",
                        "trigger": "manual", "action": "go", "allowedRoles": ["user"],
                    }],
                )
            )
            inst = engine.create_instance("Failing").instance
            with pytest.raises(Exception):
                engine.fire(inst.id, "go", actor="a", roles={"user"})
            attempt = engine.store.failed_attempts[0]
            assert attempt.details["targets"] == "***"
        finally:
            engine.close()

    def test_transfer_snapshot_is_masked(self):
        from workflow_engine.instances.children import transfer_child

        reg = fixed_registry(go="Done", mover="Moved")
        engine = Engine.build(registry=reg, mask_fields=("ssn",))
        try:
            engine.deploy(
                make_definition(
                    "Kid",
                    states=[
                        {"name": "Start", "is_start_state": True},
                        {"name": "Moved", "is_end_state": True, "outcome": "moved"},
                    ],
                    transitions=[{
                        "from": ["Start"], "targets": ["Moved"], "udf": "mover",
                        "trigger": "manual", "action": "mover", "allowedRoles": ["user"],
                    }],
                ),
                make_definition("Parent", relations={"kid": "Kid"}),
            )
            parent_a = engine.create_instance("Parent").instance
            parent_b = engine.create_instance("Parent").instance
            kid = engine.create_instance(
                "Kid", parent_id=parent_a.id, relation="kid", ctx={"ssn": "123"},
            ).instance

            transfer_child(
                engine.instances, engine.store,
                lambda iid, action, actor, roles: engine.fire(
                    iid, action, actor=actor, roles=roles
                ),
                child_id=kid.id, action="mover", new_parent_id=parent_b.id,
                new_relation="kid", actor="a", roles=frozenset({"user"}),
                masker=engine.instances._masker,
            )
            transfer_row = [
                h for h in engine.get_history(kid.id) if h.trigger == "transfer"
            ][-1]
            assert transfer_row.ctx["ssn"] == "***"
        finally:
            engine.close()
