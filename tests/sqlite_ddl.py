"""Small SQLite introspection helper, kept out of the test module on purpose.

UDF-06 refuses to register a UDF whose module imports a database library, and
tests/test_real_use_bugs.py registers UDFs, so it cannot `import sqlite3` itself.
This file has no UDFs, so the import is fine here.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def instance_history_ddl(path: str | Path) -> str:
    con = sqlite3.connect(path)
    try:
        row = con.execute(
            "select sql from sqlite_master where name = 'instance_history'"
        ).fetchone()
    finally:
        con.close()
    return row[0] if row else ""
