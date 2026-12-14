"""Command line interface for loading and validating workflow definitions per DEF-10."""

import argparse
import sys
from pathlib import Path

from workflow_engine.schema.json_serializer import DefinitionError, load_definition
from workflow_engine.validation.runner import save_draft


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="workflow-engine",
        description="Load and validate workflow definition files per tasks.md DEF-10.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # load command (DEF-10)
    load_parser = subparsers.add_parser("load", help="Load a workflow definition file")
    load_parser.add_argument("path", help="Path to workflow definition JSON file")

    # validate command
    val_parser = subparsers.add_parser("validate", help="Validate a workflow definition file")
    val_parser.add_argument("path", help="Path to workflow definition JSON file")
    val_parser.add_argument("--strict", action="store_true", help="Treat warnings as errors")

    parsed = parser.parse_args(args)
    file_path = Path(parsed.path)
    if not file_path.exists():
        sys.stderr.write(f"Error: File not found: {file_path}\n")
        return 1

    try:
        defn = load_definition(file_path)
    except DefinitionError as exc:
        sys.stderr.write(f"Error loading definition:\n{exc}\n")
        return 1

    if parsed.command == "load":
        print(f"Successfully loaded workflow '{defn.name}' version {defn.version} ({len(defn.states)} states, {len(defn.transitions)} transitions)")
        return 0

    if parsed.command == "validate":
        issues = save_draft(defn)
        errors = [i for i in issues if i.severity == "error"]
        warnings = [i for i in issues if i.severity == "warning"]
        for issue in issues:
            print(f"[{issue.severity.upper()}] {issue.code} at {issue.path}: {issue.message}")

        if errors or (parsed.strict and warnings):
            return 1
        print(f"Workflow '{defn.name}' is valid.")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
