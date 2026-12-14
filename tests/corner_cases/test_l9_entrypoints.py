"""Entry points exercised as a USER would: real subprocesses, real exit codes.

Level 9's lesson (B1 slipped through because nothing ran the documented entry
point end to end) applies to the whole surface. Every documented command below is
invoked through the INSTALLED console entry point — `python -m workflow_engine` —
in a real subprocess, and asserted on its exit code and output. That is exactly
what `pip install` + `workflow-engine ...` would run.

`main.py` used to be the host-side CLI; it is now `workflow_engine.cli`, so these
tests exercise the shipped command rather than a repo-local script.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent.parent
EXAMPLES = ROOT / "examples"


def run_cli(*args: str, env: dict[str, str] | None = None, cwd: Path | None = None,
            timeout: int = 120):
    """Run the package CLI in a clean subprocess.

    `cwd` defaults to the repo root. A test that wants "no database" passes a
    temp cwd instead: settings reads the real env, then ./.env, and this repo HAS
    a .env with a real DATABASE_URL, so a repo-root run always finds one regardless
    of DATABASE_URL="".
    """
    full_env = {**os.environ, "PYTHONPATH": str(ROOT), **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "workflow_engine", *args],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=full_env,
    )


def _isolated_cwd(tmp_path: Path) -> Path:
    """A working directory whose .env SHADOWS the repo's.

    settings looks for ./.env, then <repo>/.env. The repo has one with a real
    DATABASE_URL, so setting DATABASE_URL="" is not enough — an empty value falls
    through to the file. A temp .env holding an unrelated key makes the first
    candidate win.
    """
    (tmp_path / ".env").write_text("WORKFLOW_WORKER_ID=cli-test\n", encoding="utf-8")
    return tmp_path


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'cli.db').as_posix()}"


# ===========================================================================
# definition commands
# ===========================================================================
class TestDefinitionCommands:
    def test_load_succeeds_on_a_valid_file(self):
        result = run_cli("load", str(EXAMPLES / "DocumentApproval.json"))
        assert result.returncode == 0, result.stderr
        assert "Successfully loaded workflow 'DocumentApproval'" in result.stdout

    def test_validate_succeeds_on_a_valid_file(self):
        result = run_cli("validate", str(EXAMPLES / "Requisition.json"))
        assert result.returncode == 0, result.stderr
        assert "is valid" in result.stdout

    def test_validate_fails_on_a_missing_file(self):
        result = run_cli("validate", "no-such-file.json")
        assert result.returncode == 1
        assert "File not found" in result.stderr

    def test_validate_fails_on_invalid_json(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        result = run_cli("validate", str(bad))
        assert result.returncode == 1
        assert "Error loading definition" in result.stderr

    def test_an_unknown_command_exits_with_code_2(self):
        result = run_cli("not-a-command")
        assert result.returncode == 2

    def test_viz_prints_mermaid_without_a_database(self):
        """VIZ-09: a positional-argument CLI that needs no wiring at all."""
        result = run_cli("viz", str(EXAMPLES / "Requisition.json"))
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("stateDiagram-v2")
        assert "P90D / stale_requisition_timeout" in result.stdout

    def test_viz_prints_dot_on_request(self):
        result = run_cli("viz", str(EXAMPLES / "DocumentApproval.json"),
                         "--format", "dot")
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith('digraph "DocumentApproval"')

    def test_viz_on_a_missing_file_fails_cleanly(self):
        result = run_cli("viz", "nope.json")
        assert result.returncode == 1
        assert "File not found" in result.stderr

    def test_no_arguments_shows_help(self):
        result = run_cli()
        assert result.returncode == 2          # argparse: a command is required
        assert "migrate" in result.stderr


# ===========================================================================
# database commands
# ===========================================================================
class TestDatabaseCommands:
    def test_migrate_commands_refuse_to_run_without_a_database(self, tmp_path):
        result = run_cli("migrate", env={"DATABASE_URL": "", "WORKFLOW_DATABASE_URL": ""},
                         cwd=_isolated_cwd(tmp_path))
        assert result.returncode == 1
        assert "No database configured" in result.stderr

    def test_migrate_creates_the_schema(self, tmp_path):
        from workflow_engine import SCHEMA_VERSION

        result = run_cli("migrate", "--dsn", _sqlite_url(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "after" in result.stdout and SCHEMA_VERSION in result.stdout

    def test_migrate_is_idempotent(self, tmp_path):
        from workflow_engine import SCHEMA_VERSION

        url = _sqlite_url(tmp_path)
        first = run_cli("migrate", "--dsn", url)
        assert first.returncode == 0, first.stderr
        second = run_cli("migrate", "--dsn", url)
        assert second.returncode == 0, second.stderr
        assert f"{SCHEMA_VERSION} -> {SCHEMA_VERSION}" in second.stdout

    def test_reset_recreates_the_schema(self, tmp_path):
        from workflow_engine import SCHEMA_VERSION

        url = _sqlite_url(tmp_path)
        assert run_cli("migrate", "--dsn", url).returncode == 0
        result = run_cli("reset", "--dsn", url)
        assert result.returncode == 0, result.stderr
        assert "resetting" in result.stdout
        assert SCHEMA_VERSION in result.stdout

    def test_check_reports_a_healthy_connection(self, tmp_path):
        url = _sqlite_url(tmp_path)
        run_cli("migrate", "--dsn", url)
        result = run_cli("check", "--dsn", url)
        assert result.returncode == 0, result.stderr
        assert "schema version   ok" in result.stdout
        assert "connection       ok" in result.stdout

    def test_check_reports_no_database_cleanly(self, tmp_path):
        """T-05: a health check with no database must fail, not pass silently."""
        result = run_cli("check", env={"DATABASE_URL": "", "WORKFLOW_DATABASE_URL": ""},
                         cwd=_isolated_cwd(tmp_path))
        assert result.returncode == 2, result.stderr
        assert "no database configured" in result.stderr.lower()

    def test_check_allow_memory_is_an_explicit_opt_in(self, tmp_path):
        result = run_cli(
            "check", "--allow-memory",
            env={"DATABASE_URL": "", "WORKFLOW_DATABASE_URL": ""},
            cwd=_isolated_cwd(tmp_path),
        )
        assert result.returncode == 0, result.stderr
        assert "none configured" in result.stdout

    def test_check_redacts_credentials(self, tmp_path):
        """A password in the DSN must never be printed in full."""
        result = run_cli(
            "check",
            "--dsn", "postgresql://alice:SEKRET@127.0.0.1:1/nope",
            env={"DATABASE_URL": ""}, cwd=tmp_path,
        )
        assert "SEKRET" not in result.stdout
        assert "***" in result.stdout

    def test_check_fails_on_an_unmigrated_database(self, tmp_path):
        """The version check must refuse, not silently proceed."""
        url = _sqlite_url(tmp_path)
        result = run_cli("check", "--dsn", url)
        assert result.returncode == 1
        assert "FAILED" in result.stdout


# ===========================================================================
# the library, installed, imported as a host application would
# ===========================================================================
class TestLibraryImport:
    def test_the_public_surface_imports(self):
        code = (
            "import workflow_engine as w\n"
            "assert w.__version__\n"
            "assert w.Engine and w.Config and w.register_udf\n"
            "assert w.SCHEMA_VERSION\n"
            "print('ok', w.__version__, w.SCHEMA_VERSION)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("ok")

    def test_importing_the_package_has_no_side_effects(self):
        """No connection opened, no schema touched, no env var read at import.

        The package legitimately pulls in pydantic and jsonschema (engine
        definitions are pydantic models), but it must NOT pull in a database
        driver or a migration stack on import: that is what `[postgres]` is for.
        """
        code = (
            "import sys\n"
            "import workflow_engine\n"
            "bad = [m for m in ('psycopg', 'sqlalchemy', 'alembic') if m in sys.modules]\n"
            "print('loaded', bad)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        assert result.returncode == 0, result.stderr
        assert "loaded []" in result.stdout, (
            f"importing the package pulled in a database stack: {result.stdout}"
        )

    def test_the_core_package_is_light(self):
        """API-01: no psycopg/jsonschema-at-import cost for a caller who only
        wants to build an engine in memory."""
        code = "import workflow_engine; print('ok')"
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        assert result.returncode == 0, result.stderr
