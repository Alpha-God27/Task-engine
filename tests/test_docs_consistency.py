"""T-18..T-22: documentation cannot silently drift from the repo."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_every_example_definition_is_documented():
    examples = sorted(p.name for p in (ROOT / "examples").glob("*.json"))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = [name for name in examples if name not in readme]
    assert not missing, f"not documented in README: {missing}"


def test_no_hard_coded_test_count():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert not re.search(r"\b\d{3,4}\s+tests\b", readme)


def test_version_matches_the_package():
    import workflow_engine

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == workflow_engine.__version__


def test_changelog_mentions_the_current_version():
    import workflow_engine

    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert workflow_engine.__version__ in text


def test_readme_documents_the_new_operational_surfaces():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for term in (
        "workflow-engine init",
        "--schema",
        "mask_fields",
        "engine.metrics()",
        "workflow_engine.fire",
        "WORKFLOW_DB_DRIVER",
    ):
        assert term in readme, f"README is missing {term!r}"
