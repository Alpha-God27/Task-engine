"""UDF-06: UDFs must not touch the database.

The real guarantee is structural: a UDF receives only a copy of ctx and the
narrow EngineHandle, so there is no connection for it to use. This module adds
a second, best-effort layer: it reads the source file of a UDF and refuses to
register it if that file imports a database library.

It is a lint, not a sandbox. It cannot stop __import__("sqlite3") or an import
hidden inside another module, so keep reviewing UDF code.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterable
from pathlib import Path
from typing import Callable

DEFAULT_FORBIDDEN_IMPORTS: tuple[str, ...] = (
    "sqlalchemy",
    "sqlmodel",
    "psycopg",
    "psycopg2",
    "asyncpg",
    "aiosqlite",
    "sqlite3",
    "pymongo",
    "motor",
    "mysql",
    "pymysql",
    "peewee",
    "tortoise",
    "django.db",
)


def _forbidden_match(module: str, forbidden: Iterable[str]) -> bool:
    # "sqlite3" matches "sqlite3" and "sqlite3.dbapi2" but not "sqlite3_helpers"
    return any(module == p or module.startswith(p + ".") for p in forbidden)


def find_forbidden_imports(source: str, forbidden: Iterable[str]) -> list[str]:
    """Return one line per forbidden import found in the given source text."""
    forbidden = tuple(forbidden)
    if not forbidden:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _forbidden_match(alias.name, forbidden):
                    found.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            hit = _forbidden_match(node.module, forbidden) or any(
                _forbidden_match(f"{node.module}.{a.name}", forbidden) for a in node.names
            )
            if hit:
                found.append(f"line {node.lineno}: from {node.module} import ...")
    return found


def find_forbidden_imports_in_function(
    func: Callable, forbidden: Iterable[str]
) -> list[str]:
    """Scan the whole source file that defines `func`.

    Returns [] when the source cannot be read (REPL, exec, compiled-only code),
    because then there is nothing to inspect.
    """
    try:
        target = inspect.unwrap(func)
    except ValueError:
        return []
    code = getattr(target, "__code__", None)
    if code is None:
        return []
    path = Path(code.co_filename)
    if not path.is_file():
        return []
    try:
        source = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return find_forbidden_imports(source, forbidden)
