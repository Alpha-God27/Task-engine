"""API-01: the wheel is a library a host application can install.

This does what a user does — build the wheel, install it into a throwaway venv,
import it — because every packaging bug so far was invisible from inside the
repo's own test run. The wheel used to install six generic top-level packages
(`db`, `schema`, `udf`, ...) and had no `workflow_engine` module at all.

Marked `slow` and skipped unless PACKAGING_TEST=1: it builds a wheel and creates
a venv, which is minutes, not milliseconds. CI runs it explicitly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("PACKAGING_TEST") != "1",
        reason="builds a wheel and a venv; set PACKAGING_TEST=1 to run",
    ),
]


def run(cmd, *, cwd=None, env=None, timeout=600):
    result = subprocess.run(
        [str(c) for c in cmd], cwd=str(cwd or ROOT), capture_output=True,
        text=True, timeout=timeout, env={**os.environ, **(env or {})},
    )
    assert result.returncode == 0, (
        f"{' '.join(map(str, cmd))} failed\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}"
    )
    return result.stdout


@pytest.fixture(scope="module")
def wheel():
    built = list(DIST.glob("*.whl"))
    if not built:
        run(["uv", "build", "--wheel", "--no-cache"])
    wheels = sorted(DIST.glob("*.whl"), key=lambda p: p.stat().st_mtime)
    assert wheels, "no wheel was produced"
    return wheels[-1]


@pytest.fixture(scope="module")
def host_env(wheel):
    tmp = Path(tempfile.mkdtemp())
    venv = tmp / "venv"
    run([sys.executable, "-m", "venv", venv])
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    run([py, "-m", "pip", "install", "-q", wheel])
    yield {"py": py, "venv": venv, "tmp": tmp, "wheel": wheel}
    shutil.rmtree(tmp, ignore_errors=True)


# ===========================================================================
class TestWheelContents:
    def test_only_the_workflow_engine_package_is_installed(self, wheel):
        """No `db/`, no `schema/`: the wheel must not collide with a host app."""
        with zipfile.ZipFile(wheel) as zf:
            names = zf.namelist()
        top = {
            n.split("/")[0] for n in names
            if "/" in n and not n.startswith("workflow_engine-")
        }
        top.discard("workflow_engine")
        stray = {t for t in top if not t.endswith((".dist-info", ".data"))}
        assert stray == set(), f"wheel installs unexpected top-level packages: {stray}"

    def test_runtime_data_ships_in_the_wheel(self, wheel):
        with zipfile.ZipFile(wheel) as zf:
            names = set(zf.namelist())
        for path in (
            "workflow_engine/schema/workflow_definition.schema.json",
            "workflow_engine/migrations/env.py",
            "workflow_engine/alembic.ini",
            "workflow_engine/grants.sql",
        ):
            assert path in names, f"wheel is missing {path}"
        versions = [n for n in names if "/migrations/versions/" in n and n.endswith(".py")]
        assert len(versions) >= 7, f"only {len(versions)} migrations shipped"

    def test_every_public_module_ships(self, wheel):
        """A module added to the package must reach the wheel.

        This is the check that would have caught `py.typed` sitting at the repo
        root, and it is why the new API/VIZ/HTTP/testing modules are listed here
        explicitly rather than trusted to the package glob.
        """
        with zipfile.ZipFile(wheel) as zf:
            names = set(zf.namelist())
        for module in (
            "workflow_engine/__init__.py",
            "workflow_engine/engine.py",
            "workflow_engine/config.py",
            "workflow_engine/cli.py",
            "workflow_engine/api.py",
            "workflow_engine/viz.py",
            "workflow_engine/http.py",
            "workflow_engine/py.typed",
            "workflow_engine/testing/__init__.py",
            "workflow_engine/testing/pytest_plugin.py",
        ):
            assert module in names, f"wheel is missing {module}"


# ===========================================================================
class TestInstalledLibrary:
    def test_the_public_surface_imports(self, host_env):
        out = run([host_env["py"], "-c", (
            "import workflow_engine as w\n"
            "print(w.__version__, w.SCHEMA_VERSION, w.Engine.__name__, w.Config.__name__)\n"
        )])
        assert out.split()[2] == "Engine"

    def test_a_core_install_does_not_import_psycopg(self, host_env):
        """The core extra must stay driver-free."""
        out = run([host_env["py"], "-c", (
            "import sys, workflow_engine\n"
            "print('psycopg' in sys.modules)\n"
        )])
        assert out.strip() == "False"

    def test_the_generic_packages_are_gone(self, host_env):
        result = subprocess.run(
            [str(host_env["py"]), "-c", "import db"],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0

    def test_an_engine_runs_a_workflow(self, host_env):
        out = run([host_env["py"], "-c", (
            "from workflow_engine import Engine, Config, UdfRegistry\n"
            "reg = UdfRegistry(); reg.register('go')(lambda ctx, e: 'Done')\n"
            "eng = Engine(Config(registry=reg))\n"
            "eng.deploy({'name':'T','version':1,"
            "'states':[{'name':'S','is_start_state':True},"
            "{'name':'Done','is_end_state':True,'outcome':'ok'}],"
            "'transitions':[{'from':['S'],'targets':['Done'],'udf':'go',"
            "'trigger':'manual','action':'go','allowedRoles':['r']}]})\n"
            "i = eng.create_instance('T').instance\n"
            "eng.fire(i.id, 'go', actor='a', roles={'r'})\n"
            "print(eng.get_instance(i.id).state)\n"
        )])
        assert out.strip() == "Done"

    def test_the_console_script_is_installed(self, host_env):
        bin_dir = host_env["venv"] / ("Scripts" if os.name == "nt" else "bin")
        cli = bin_dir / ("workflow-engine.exe" if os.name == "nt" else "workflow-engine")
        assert cli.exists(), f"console script missing at {cli}"
        out = run([cli, "--help"])
        assert "migrate" in out and "scheduler" in out

    def test_migrate_refuses_cleanly_without_the_extra(self, host_env):
        """Migrating needs alembic; the error must name it, not traceback vaguely."""
        result = subprocess.run(
            [str(host_env["py"]), "-c",
             "from workflow_engine.db.migrations import latest_revision; latest_revision()"],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode != 0
        assert "alembic" in result.stderr
