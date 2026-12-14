"""Regenerate the committed JSON Schema from the pydantic models.

The schema file is a BUILD ARTIFACT of the models: hand-editing it makes it drift,
which is exactly what tests/test_schema.py::test_json_schema_file_drift_prevention
catches. Run this after changing a model:

    uv run python workflow_engine/schema/regenerate_schema.py
"""

from __future__ import annotations

import json
from pathlib import Path

from workflow_engine.schema.json_serializer import get_workflow_schema

TARGET = Path(__file__).resolve().parent / "workflow_definition.schema.json"


def main() -> int:
    schema = get_workflow_schema()
    TARGET.write_text(
        json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"wrote {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
