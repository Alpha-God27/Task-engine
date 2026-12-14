"""The `workflow-engine` command.

    workflow-engine migrate --dsn $DATABASE_URL     # create/upgrade the schema
    workflow-engine check                           # schema version + connectivity
    workflow-engine scheduler                       # run the scheduler loop
    workflow-engine validate workflows/doc.json     # validate a definition
    workflow-engine load workflows/doc.json         # load (parse) a definition
    workflow-engine reset --dsn ...                 # drop and recreate (destructive)
    workflow-engine init                            # interactive first-run setup

Every command that touches a database takes `--dsn`, falling back to
WORKFLOW_DATABASE_URL, then DATABASE_URL — the same order `Config` uses, so the
CLI and the application cannot disagree about which database they mean.

`--schema` (or WORKFLOW_SCHEMA) selects the PostgreSQL schema for the tables and
for `alembic_version`. It used to be read from a function attribute that nothing
set, so the documented `Config(schema=...)` + `workflow-engine migrate` sequence
migrated `public` and then failed the engine's startup check (T-01).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

DSN_HELP = "database URL (default: WORKFLOW_DATABASE_URL, then DATABASE_URL)"
SCHEMA_HELP = (
    "PostgreSQL schema for this library's tables and alembic_version "
    "(default: WORKFLOW_SCHEMA, else public)"
)
ROLE_HELP = "also apply grants for this application role"


def _resolve_dsn(args: argparse.Namespace) -> str | None:
    from workflow_engine.config import resolve_dsn

    return resolve_dsn(getattr(args, "dsn", None))


def _resolve_schema(args: argparse.Namespace) -> str | None:
    """T-01: --schema, then WORKFLOW_SCHEMA, validated before any SQL runs."""
    value = getattr(args, "schema", None) or os.environ.get("WORKFLOW_SCHEMA") or None
    if value is None:
        return None
    from workflow_engine.db.config import is_identifier

    if not is_identifier(value):
        sys.stderr.write(
            f"Error: invalid schema name {value!r}; expected letters, digits and "
            "underscores, not starting with a digit (max 63 characters).\n"
        )
        raise SystemExit(2)
    return value


def _resolve_role(role: str | None) -> str | None:
    """T-02: validate --app-role before it is ever interpolated into SQL."""
    if role is None:
        return None
    from workflow_engine.db.config import is_identifier

    if not is_identifier(role):
        sys.stderr.write(
            f"Error: invalid application role {role!r}; expected a plain SQL "
            "identifier (letters, digits, underscores; max 63 characters).\n"
        )
        raise SystemExit(2)
    return role


def _adapter_for(dsn: str | None, schema: str | None = None):
    from workflow_engine.db import create_db_adapter
    from workflow_engine.db.config import DBConfig

    if not dsn:
        sys.stderr.write(
            "No database configured. Pass --dsn or set WORKFLOW_DATABASE_URL / "
            "DATABASE_URL.\n"
        )
        return None
    adapter = create_db_adapter(DBConfig.from_url(dsn, schema=schema))
    adapter.connect()
    return adapter


def _redact(url: str | None) -> str:
    if not url:
        return "(none)"
    scheme, _, rest = url.partition("://")
    if "@" in rest:
        credentials, _, host = rest.partition("@")
        user, _, _password = credentials.partition(":")
        return f"{scheme}://{user}:***@{host}"
    return url


def _quote(value: str) -> str:
    """Double-quote a validated identifier. Never call this unvalidated."""
    return '"' + value.replace('"', '""') + '"'


def _schema_for_sql(schema: str | None) -> str:
    return schema or "public"


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_migrate(args: argparse.Namespace) -> int:
    from workflow_engine.db.migrations import current, migrate

    schema = _resolve_schema(args)
    role = _resolve_role(getattr(args, "app_role", None))
    dsn = _resolve_dsn(args)
    adapter = _adapter_for(dsn, schema)
    if adapter is None:
        return 1
    try:
        print(f"database {_redact(dsn)}")
        if schema:
            print(f"schema   {schema}")
        print(f"before   {current(adapter) or '<empty>'}")
        print(f"after    {migrate(adapter, schema=schema)}")
        if role:
            print()
            if adapter.dialect != "postgresql":
                print("-- grants skipped: application roles are a PostgreSQL feature")
            else:
                try:
                    _write_grants(adapter, role, schema)
                except Exception as exc:  # noqa: BLE001 - report, never half-apply
                    sys.stderr.write(
                        f"Error applying grants: {type(exc).__name__}: {exc}\n"
                    )
                    return 1
        return 0
    finally:
        adapter.disconnect()


def _write_grants(adapter, role: str, schema: str | None) -> None:
    """PER-08: print and apply the app-role grants, all in one transaction.

    The app role gets SELECT/INSERT on everything and deliberately no UPDATE or
    DELETE on instance_history. The append-only trigger in the schema enforces the
    same rule even if a grant is misconfigured, which is why this is a template and
    not the only line of defence.

    T-02: the schema is the REAL schema (not always `public`), and both identifiers
    are validated and quoted, never interpolated raw.
    """
    from importlib import resources

    template = (Path(str(resources.files("workflow_engine"))) / "grants.sql").read_text(
        encoding="utf-8"
    )
    sql = template.replace("{{app_role}}", _quote(role)).replace(
        "{{schema}}", _quote(_schema_for_sql(schema))
    )
    statements = _split_statements(sql)
    with adapter.transaction() as tx:
        for statement in statements:
            tx.execute(statement)
    print(f"-- done: {role} has SELECT/INSERT, no UPDATE/DELETE on instance_history")


def _split_statements(sql: str) -> list[str]:
    """Split on semicolons, ignoring comments and blank statements."""
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
    return [part.strip() for part in "\n".join(lines).split(";") if part.strip()]


def cmd_check(args: argparse.Namespace) -> int:
    from workflow_engine import SCHEMA_VERSION
    from workflow_engine.db.migrations import (
        SchemaVersionError,
        check_schema_version,
        current,
        latest_revision,
    )

    ok = True
    print(f"package version  {_package_version()}")
    print(f"schema expected  {SCHEMA_VERSION}")
    print(f"schema on disk   {latest_revision()}")

    dsn = _resolve_dsn(args)
    if not dsn:
        if getattr(args, "allow_memory", False):
            print("database         none configured (in-memory adapters only; --allow-memory)")
            return 0
        sys.stderr.write(
            "Error: no database configured. Pass --dsn or set WORKFLOW_DATABASE_URL / "
            "DATABASE_URL, or pass --allow-memory for a library-only check.\n"
        )
        return 2

    schema = _resolve_schema(args)
    print(f"database         {_redact(dsn)}")
    if schema:
        print(f"schema           {schema}")
    adapter = _adapter_for(dsn, schema)
    if adapter is None:
        return 1
    try:
        applied = current(adapter)
        print(f"schema applied   {applied or '<none>'}")
        try:
            check_schema_version(adapter)
            print("schema version   ok")
        except SchemaVersionError as exc:
            print(f"schema version   FAILED ({exc.status}): {exc}")
            ok = False

        healthy = adapter.ping()
        print(f"connection       {'ok' if healthy else 'FAILED'} ({adapter.dialect})")
        ok = ok and healthy
    finally:
        adapter.disconnect()

    # UDF-09 needs the HOST's registry. With --udf-module module:factory we can
    # import it; without one, say so rather than pretending to check something.
    if getattr(args, "udf_module", None):
        try:
            _check_live_udfs(dsn, schema, args.udf_module)
            print("UDF startup      ok")
        except Exception as exc:      # noqa: BLE001 - a check reports, never crashes
            print(f"UDF startup      FAILED: {type(exc).__name__}: {exc}")
            ok = False
    else:
        print("UDF startup      checked by Engine(...) at application start, not here")
    return 0 if ok else 1


def _check_live_udfs(dsn: str, schema: str | None, spec: str) -> None:
    """UDF-09 from the CLI: import ``module:factory`` and run the startup check.

    `factory` defaults to `build_registry`. The factory returns a UdfRegistry the
    host has already populated (the same one its application passes to Engine).
    """
    import importlib

    module_name, _, factory_name = spec.partition(":")
    module_name = module_name.strip()
    factory_name = factory_name.strip() or "build_registry"
    if not module_name:
        raise ValueError("--udf-module expects module[:factory]")
    module = importlib.import_module(module_name)
    try:
        factory = getattr(module, factory_name)
    except AttributeError as exc:
        raise ValueError(
            f"{module_name!r} has no {factory_name!r}; pass module:factory"
        ) from exc

    from workflow_engine import Config, Engine

    registry = factory()
    engine = Engine(Config(dsn=dsn, schema=schema, registry=registry, check_schema=False))
    try:
        engine.verify_live_udfs()
    finally:
        engine.close()


def cmd_scheduler(args: argparse.Namespace) -> int:
    """TIM-13: run the scheduler as its own process.

    Several of these are safe at once: timers are claimed with SKIP LOCKED.
    """
    from workflow_engine import Config, Engine

    dsn = _resolve_dsn(args)
    if not dsn:
        sys.stderr.write("The scheduler needs a database (--dsn or DATABASE_URL).\n")
        return 1
    schema = _resolve_schema(args)
    engine = Engine(
        Config(
            dsn=dsn,
            schema=schema,
            worker_id=args.worker_id,
            timer_max_attempts=args.max_attempts,
            check_schema=False,     # a scheduler may start before/while migrating
            env_fallback=True,
        )
    )
    try:
        print(f"scheduler {args.worker_id} starting; interval {args.interval}s")
        engine.run_scheduler_forever(interval_seconds=args.interval)
        return 0
    except KeyboardInterrupt:
        print("\nscheduler stopped")
        return 0
    finally:
        engine.close()


def cmd_validate(args: argparse.Namespace) -> int:
    from workflow_engine.schema.json_serializer import DefinitionError, load_definition
    from workflow_engine.validation.runner import save_draft

    file_path = Path(args.path)
    if not file_path.exists():
        sys.stderr.write(f"Error: File not found: {file_path}\n")
        return 1
    try:
        defn = load_definition(file_path)
    except DefinitionError as exc:
        sys.stderr.write(f"Error loading definition:\n{exc}\n")
        return 1

    issues = save_draft(defn)
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    for issue in issues:
        print(f"[{issue.severity.upper()}] {issue.code} at {issue.path}: {issue.message}")

    if errors or (args.strict and warnings):
        return 1
    print(f"Workflow '{defn.name}' is valid.")
    return 0


def cmd_load(args: argparse.Namespace) -> int:
    from workflow_engine.schema.json_serializer import DefinitionError, load_definition

    file_path = Path(args.path)
    if not file_path.exists():
        sys.stderr.write(f"Error: File not found: {file_path}\n")
        return 1
    try:
        defn = load_definition(file_path)
    except DefinitionError as exc:
        sys.stderr.write(f"Error loading definition:\n{exc}\n")
        return 1
    print(
        f"Successfully loaded workflow '{defn.name}' version {defn.version} "
        f"({len(defn.states)} states, {len(defn.transitions)} transitions)"
    )
    return 0


def cmd_viz(args: argparse.Namespace) -> int:
    """VIZ-09: print a definition's graph, or write diagrams into a directory.

    Reads the JSON files directly, so it needs no database and works on a draft.
    With `--out DIR` it writes files instead of printing; that is the answer to
    "where are the diagrams?".
    """
    from workflow_engine.schema.json_serializer import DefinitionError, load_definition
    from workflow_engine.viz import build_graph, to_dot, to_mermaid, write_graph

    paths = [Path(p) for p in args.path]
    for file_path in paths:
        if not file_path.exists():
            sys.stderr.write(f"Error: File not found: {file_path}\n")
            return 1

    try:
        definitions = [load_definition(p) for p in paths]
    except DefinitionError as exc:
        sys.stderr.write(f"Error loading definition:\n{exc}\n")
        return 1

    if args.out:
        formats = tuple(args.format or ("mermaid", "dot", "html", "md"))
        written: list[Path] = []
        for path, defn in zip(paths, definitions):
            written += write_graph(
                args.out, defn.name, graph=build_graph(defn), formats=formats
            )
        # a hierarchy across everything given, when it makes sense
        by_name = {d.name: d for d in definitions}
        root_name = definitions[0].name
        if any(d.relations for d in definitions):
            from workflow_engine.viz import build_hierarchy

            def resolve(name: str):
                if name in by_name:
                    return by_name[name]
                raise FileNotFoundError(
                    f"{root_name}'s hierarchy references {name!r}, which was not "
                    f"passed to this command; include {name}.json"
                )

            try:
                root = build_hierarchy(root_name, resolve=resolve)
            except FileNotFoundError as exc:
                sys.stderr.write(f"note: {exc}\n")
            else:
                written += write_graph(
                    args.out, f"{root_name}.hierarchy",
                    hierarchy=root, formats=formats,
                )

        for path in written:
            print(path)
        print(f"\n{len(written)} file(s) written to {args.out}")
        return 0

    # printing to stdout: one definition at a time
    if len(definitions) > 1:
        sys.stderr.write(
            "pass --out DIR to write several diagrams, or one file to print\n"
        )
        return 1
    graph = build_graph(definitions[0])
    fmt = (args.format or ["mermaid"])[0]
    if fmt == "dot":
        print(to_dot(graph))
    elif fmt == "mermaid":
        print(to_mermaid(graph))
    else:
        sys.stderr.write(f"stdout only supports mermaid and dot, not {fmt}\n")
        return 1
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    from workflow_engine.db.migrations import reset

    schema = _resolve_schema(args)
    dsn = _resolve_dsn(args)
    adapter = _adapter_for(dsn, schema)
    if adapter is None:
        return 1
    try:
        print(f"resetting {_redact(dsn)}")
        if schema:
            print(f"schema   {schema}")
        print(f"after: {reset(adapter)}")
        return 0
    finally:
        adapter.disconnect()


def cmd_init(args: argparse.Namespace) -> int:
    """T-09 / D-01: opt-in first-run wizard. Never runs on import."""
    from workflow_engine.init_wizard import run_init

    return run_init(args)


def _package_version() -> str:
    from workflow_engine import __version__

    return __version__


# ---------------------------------------------------------------------------
def _add_schema(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--schema", default=None, help=SCHEMA_HELP)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workflow-engine",
        description="Workflow engine: migrate, check and run.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate", help="create or upgrade the database schema")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--app-role", help=ROLE_HELP)
    _add_schema(p)
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("check", help="report schema version and connectivity (UDF-09)")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument(
        "--allow-memory", action="store_true",
        help="exit 0 when no database is configured (library-only check)",
    )
    p.add_argument(
        "--udf-module", default=None,
        help="module[:factory] returning a UdfRegistry, for the UDF-09 check",
    )
    _add_schema(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("scheduler", help="run the timer scheduler until interrupted")
    p.add_argument("--dsn", help=DSN_HELP)
    p.add_argument("--worker-id", default="scheduler-1")
    p.add_argument("--interval", type=float, default=5.0, help="seconds between polls")
    p.add_argument("--max-attempts", type=int, default=3)
    _add_schema(p)
    p.set_defaults(func=cmd_scheduler)

    p = sub.add_parser("validate", help="validate a workflow definition file")
    p.add_argument("path")
    p.add_argument("--strict", action="store_true", help="treat warnings as errors")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("load", help="load (parse) a workflow definition file")
    p.add_argument("path")
    p.set_defaults(func=cmd_load)

    p = sub.add_parser("viz", help="print a definition's graph, or write diagram files")
    p.add_argument("path", nargs="+", help="one or more workflow definition JSON files")
    p.add_argument(
        "--format", action="append",
        choices=["mermaid", "dot", "html", "md", "svg", "png"],
        help="output format; repeatable. Default mermaid (stdout) or "
             "mermaid,dot,html,md (with --out)",
    )
    p.add_argument(
        "--out", metavar="DIR",
        help="write diagrams into DIR instead of printing to stdout",
    )
    p.set_defaults(func=cmd_viz)

    p = sub.add_parser("reset", help="DROP this library's tables and recreate them")
    p.add_argument("--dsn", help=DSN_HELP)
    _add_schema(p)
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("init", help="interactive first-run setup (writes .env)")
    p.add_argument("--db", help="DSN to use; skips the backend prompt")
    p.add_argument("--schema", default=None, help=SCHEMA_HELP)
    p.add_argument("--non-interactive", action="store_true",
                   help="require --db and never prompt")
    p.add_argument("--force", action="store_true", help="overwrite an existing .env")
    p.add_argument("--no-migrate", action="store_true",
                   help="write .env without running migrate")
    p.set_defaults(func=cmd_init)

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
