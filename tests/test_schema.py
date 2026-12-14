"""Unit tests for the schema package internals (serializer, loader, JSON schema, and CLI).

The canonical specification tests for DEF-01 to DEF-10 are in tests/test_tasks_spec.py.
"""

import json
from pathlib import Path
import pytest

from workflow_engine.schema.cli import main as cli_main
from workflow_engine.schema.json_serializer import (
    SCHEMA_FILE_PATH,
    DefinitionError,
    get_workflow_schema,
    load_definition,
)

FIXTURES_DIR = Path(__file__).parent.parent / "examples"


class TestSchemaPackageInternals:
    def test_json_schema_file_drift_prevention(self):
        """Committed schema file must strictly match generated Pydantic schema."""
        assert SCHEMA_FILE_PATH.exists()
        committed_schema = json.loads(SCHEMA_FILE_PATH.read_text(encoding="utf-8"))
        generated_schema = get_workflow_schema()
        assert committed_schema == generated_schema

    def test_load_definition_from_dict(self):
        data = {
            "name": "DictLoadWF",
            "version": 1,
            "states": [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True, "outcome": "ok"}],
            "transitions": [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "P1D"}],
        }
        defn = load_definition(data)
        assert defn.name == "DictLoadWF"

    def test_load_definition_from_string(self):
        json_str = json.dumps({
            "name": "StrLoadWF",
            "version": 1,
            "states": [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True, "outcome": "ok"}],
            "transitions": [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "P1D"}],
        })
        defn = load_definition(json_str)
        assert defn.name == "StrLoadWF"

    def test_load_definition_from_path(self):
        doc_path = FIXTURES_DIR / "DocumentApproval.json"
        defn = load_definition(doc_path)
        assert defn.name == "DocumentApproval"

    def test_load_definition_from_bytes(self):
        raw_bytes = json.dumps({
            "name": "BytesLoadWF",
            "version": 1,
            "states": [{"name": "A", "is_start_state": True}, {"name": "B", "is_end_state": True, "outcome": "ok"}],
            "transitions": [{"from": ["A"], "targets": ["B"], "udf": "u", "trigger": "timer", "after": "P1D"}],
        }).encode("utf-8")
        defn = load_definition(raw_bytes)
        assert defn.name == "BytesLoadWF"

    def test_load_definition_invalid_json_syntax(self):
        with pytest.raises(DefinitionError) as exc_info:
            load_definition("{bad json syntax")
        assert any("Invalid JSON text" in err for err in exc_info.value.errors)

    def test_load_definition_rejects_non_dict_non_string_type(self):
        with pytest.raises(DefinitionError) as exc_info:
            load_definition(12345)  # invalid input type
        assert any("Expected a mapping, string, bytes, or Path" in err for err in exc_info.value.errors)


class TestCliCommandInternals:
    def test_cli_load_success(self, capsys):
        doc_path = FIXTURES_DIR / "DocumentApproval.json"
        exit_code = cli_main(["load", str(doc_path)])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Successfully loaded workflow 'DocumentApproval'" in captured.out

    def test_cli_validate_success(self, capsys):
        doc_path = FIXTURES_DIR / "DocumentApproval.json"
        exit_code = cli_main(["validate", str(doc_path)])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Workflow 'DocumentApproval' is valid." in captured.out

    def test_cli_missing_file_error(self, capsys):
        exit_code = cli_main(["load", "non_existent_file_xyz.json"])
        assert exit_code == 1
        captured = capsys.readouterr()
        assert "File not found" in captured.err

    def test_cli_invalid_file_error(self, tmp_path, capsys):
        bad_file = tmp_path / "bad.json"
        bad_file.write_text("{\"not\": \"valid workflow\"}")
        exit_code = cli_main(["load", str(bad_file)])
        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Error loading definition" in captured.err
