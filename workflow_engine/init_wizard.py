"""T-09 / D-01: the opt-in `workflow-engine init` wizard.

The library itself never asks which database to use: `Engine(Config(...))` is
explicit and importing the package reads nothing. This module is the one place a
first-time user is guided, and it only runs when `init` is typed on a terminal.

Rules this module keeps:

* no prompt when stdin is not a TTY, when `--non-interactive` is passed, or when
  `CI` is set — those modes require `--db`;
* no prompt, no file read and no import side effect in `import workflow_engine`;
* `.env` is written atomically, and an existing file is not overwritten without
  `--force` (or a confirmed answer);
* Ctrl-C before the write leaves the filesystem untouched.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

DEFAULT_SQLITE = "sqlite:///workflow.db"
DEFAULT_POSTGRES = "postgresql://user:password@localhost:5432/workflow_engine"


def _is_interactive() -> bool:
    if os.environ.get("CI"):
        return False
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    marker = "Y/n" if default else "y/N"
    value = input(f"{prompt} [{marker}]: ").strip().lower()
    if not value:
        return default
    return value in ("y", "yes")


def _choose_backend() -> str:
    print("\nWhich database should the workflow engine use?\n")
    print("  1) SQLite file      (development; no server)")
    print("  2) PostgreSQL       (production)")
    print("  3) In-memory        (tests; data is lost on exit)\n")
    while True:
        choice = _ask("choice", "1")
        if choice in ("1", "2", "3"):
            break
        print("  enter 1, 2 or 3")
    if choice == "1":
        path = _ask("SQLite file", "workflow.db")
        return f"sqlite:///{path}"
    if choice == "2":
        return _ask("PostgreSQL DSN", DEFAULT_POSTGRES)
    return "sqlite:///:memory:"


def _write_env(database_url: str, schema: str | None, *, force: bool) -> Path:
    path = Path(".env")
    if path.exists() and not force:
        if not _is_interactive():
            raise FileExistsError(
                ".env already exists; pass --force to overwrite it"
            )
        if not _ask_yes_no(".env already exists. Overwrite it?", default=False):
            raise FileExistsError(".env left unchanged")

    lines = [
        "# Written by `workflow-engine init`.",
        f"DATABASE_URL={database_url}",
    ]
    if schema:
        lines.append(f"WORKFLOW_SCHEMA={schema}")
    lines.append("")
    content = "\n".join(lines)

    tmp = path.with_name(".env.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _migrate(database_url: str, schema: str | None) -> None:
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig
    from workflow_engine.db.migrations import current, migrate

    adapter = create_db_adapter(DBConfig.from_url(database_url, schema=schema))
    adapter.connect()
    try:
        print(f"migrating {database_url} ...")
        print(f"before   {current(adapter) or '<empty>'}")
        print(f"after    {migrate(adapter, schema=schema)}")
    finally:
        adapter.disconnect()


def run_init(args) -> int:
    """Entry point for `workflow-engine init`."""
    try:
        from workflow_engine.db.config import DBConfig

        interactive = _is_interactive() and not getattr(args, "non_interactive", False)
        if not interactive and not getattr(args, "db", None):
            sys.stderr.write(
                "Error: init needs an interactive terminal, or pass --db with "
                "--non-interactive.\n"
            )
            return 2

        if interactive:
            database_url = getattr(args, "db", None) or _choose_backend()
            schema = getattr(args, "schema", None)
            if schema is None and database_url.startswith(("postgres://", "postgresql://")):
                schema = _ask("PostgreSQL schema (blank for public)", "")
            schema = schema or None
            do_migrate = (not getattr(args, "no_migrate", False)) and _ask_yes_no(
                "Run migrate now?", default=True
            )
        else:
            database_url = getattr(args, "db", None)
            schema = getattr(args, "schema", None) or None
            do_migrate = not getattr(args, "no_migrate", False)

        # Validate the URL before touching the database or writing a file.
        config = DBConfig.from_url(database_url, schema=schema)
        if config.driver == "sqlite" and config.database == ":memory:":
            do_migrate = False       # T-04: in-memory cannot be migrated by a
                                    # separate Alembic connection; no tables needed
                                    # for a throwaway config.

        if do_migrate:
            _migrate(database_url, schema)

        path = _write_env(database_url, schema, force=bool(getattr(args, "force", False)))
        print(f"\nwrote {path}")
        print("next:")
        print("  workflow-engine check")
        if config.driver == "postgres" and not do_migrate:
            print(f"  workflow-engine migrate --dsn {database_url}")
        print("  python examples/demo.py --seed")
        return 0
    except KeyboardInterrupt:
        sys.stderr.write("\ncancelled; no files were written\n")
        return 130
    except FileExistsError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    except Exception as exc:          # noqa: BLE001 - a wizard reports, never crashes
        sys.stderr.write(f"Error: {type(exc).__name__}: {exc}\n")
        return 1
