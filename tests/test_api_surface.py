"""API-02/API-03 additions: the functions the task list names by hand."""

from __future__ import annotations

import pytest

from workflow_engine import Config, Engine
from workflow_engine.testing import fixed_registry, make_definition


@pytest.fixture
def engine():
    eng = Engine(Config(registry=fixed_registry(go="Done", stay="Loop")))
    eng.deploy(make_definition("Demo"))
    yield eng
    eng.close()


class TestFindStuckOnTheEngine:
    def test_it_is_a_method_on_the_engine(self, engine):
        """API-02 names find_stuck; it must be callable without passing the engine."""
        found = engine.find_stuck()
        assert isinstance(found, list)

    def test_a_fresh_instance_is_not_stuck(self, engine):
        engine.create_instance("Demo")
        assert engine.find_stuck() == []

    def test_an_idle_instance_past_the_threshold_is_stuck(self, engine):
        from datetime import timedelta

        from workflow_engine.testing import FakeClock

        clock = FakeClock()
        eng = Engine(Config(registry=fixed_registry(go="Done"), clock=clock))
        try:
            eng.deploy(make_definition("Idle"))
            inst = eng.create_instance("Idle").instance
            assert eng.find_stuck(older_than=timedelta(hours=1)) == []

            clock.advance(hours=2)
            stuck = eng.find_stuck(older_than=timedelta(hours=1))
            assert [s.instance.id for s in stuck] == [inst.id]
        finally:
            eng.close()


class TestModuleLevelApi02:
    def test_validate_definition_is_pure_and_needs_no_engine(self):
        """The one API-02 function that must work with nothing configured."""
        from workflow_engine import validate_definition

        issues = validate_definition(make_definition("Pure"))
        assert issues == []

    def test_validate_definition_reports_a_bad_body(self):
        from workflow_engine import validate_definition

        body = make_definition("Bad", states=[{"name": "Only", "is_start_state": True}])
        codes = [i.code for i in validate_definition(body)]
        assert "NO_END_STATE" in codes

    def test_validate_definition_rejects_a_non_mapping(self):
        from workflow_engine import validate_definition

        with pytest.raises(Exception):
            validate_definition("{not json")

    def test_module_level_save_and_publish_use_the_default_engine(self):
        """API-02's module-level functions delegate to a process-wide engine."""
        from workflow_engine import set_default_engine

        eng = Engine(Config(registry=fixed_registry(go="Done")))
        set_default_engine(eng)
        try:
            import workflow_engine

            workflow_engine.save_draft(make_definition("ModuleLevel"))
            workflow_engine.publish(
                workflow_engine.versioning.model.DefinitionRef("ModuleLevel", 1)
            )
            assert eng.latest_published("ModuleLevel") is not None
        finally:
            set_default_engine(None)
            eng.close()

    def test_module_level_export_functions_exist(self):
        from workflow_engine import export_graph, export_hierarchy

        assert callable(export_graph)
        assert callable(export_hierarchy)


class TestVizOnTheEngine:
    def test_export_graph_is_a_method(self, engine):
        assert engine.export_graph("Demo").startswith("stateDiagram-v2")

    def test_export_hierarchy_is_a_method(self, engine):
        # Demo has no relations, so this is just its own node.
        # The label carries the name, the depth role and the version, as
        # "Demo<br/><small>root · v1</small>" — asserting the pieces, not a
        # concatenation that the label format no longer uses.
        out = engine.export_hierarchy("Demo")
        assert "Demo<br/>" in out
        assert "root" in out
        assert "v1" in out
        assert '(["Demo' in out          # the root is a stadium

    def test_a_specific_version_can_be_drawn(self, engine):
        out = engine.export_graph("Demo", version=1)
        assert "Start" in out
