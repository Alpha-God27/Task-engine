"""T-09 / D-01: the opt-in init wizard never prompts in non-interactive modes."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

from workflow_engine.init_wizard import run_init


def _args(**overrides):
    base = dict(db=None, schema=None, non_interactive=True, force=False, no_migrate=True)
    base.update(overrides)
    return SimpleNamespace(**base)


class TestNonInteractive:
    def test_writes_env_from_explicit_db(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        code = run_init(_args(db="sqlite:///workflow.db", force=True))
        assert code == 0
        env = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "DATABASE_URL=sqlite:///workflow.db" in env

    def test_no_db_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert run_init(_args()) == 2
        assert not (tmp_path / ".env").exists()

    def test_existing_env_is_not_overwritten_without_force(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".env").write_text("DATABASE_URL=sqlite:///old.db\n", encoding="utf-8")
        code = run_init(_args(db="sqlite:///new.db", force=False))
        assert code == 1
        assert "old.db" in (tmp_path / ".env").read_text(encoding="utf-8")

    def test_invalid_dsn_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        code = run_init(_args(db="not-a-url", force=True))
        assert code == 1
        assert not (tmp_path / ".env").exists()


class TestInteractive:
    def test_scripted_answers_write_env(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("workflow_engine.init_wizard._is_interactive", lambda: True)

        answers = iter(["1", "dev.db", "n"])
        monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

        code = run_init(_args(non_interactive=False))
        assert code == 0
        env = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "DATABASE_URL=sqlite:///dev.db" in env

    def test_ctrl_c_leaves_no_files(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("workflow_engine.init_wizard._is_interactive", lambda: True)

        def interrupt(prompt=""):
            raise KeyboardInterrupt

        monkeypatch.setattr("builtins.input", interrupt)
        code = run_init(_args(non_interactive=False))
        assert code == 130
        assert not (tmp_path / ".env").exists()


class TestImportNeverPrompts:
    def test_import_with_stdin_closed(self):
        result = subprocess.run(
            [sys.executable, "-c", "import workflow_engine; print('ok')"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "ok"
