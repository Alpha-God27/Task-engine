"""Settings loaded from the environment / .env file.

One place that knows how to read configuration, so no adapter reaches for
os.environ itself. A missing DATABASE_URL is not an error: it means "use the
in-memory adapters", which is how the test suite runs with no server.

Reading .env does NOT mutate os.environ. It is parsed into a private dict and
used as a fallback, so two Settings objects built from different files in the
same process cannot contaminate each other (which is exactly what a test suite
does).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from workflow_engine.db.config import DBConfig


def parse_dotenv(path: Path) -> dict[str, str]:
    """Parse KEY=value lines. Ignores blanks and # comments."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def _discover(*, dotenv: Path | None) -> dict[str, str]:
    """Read the .env file: an explicit path, else ./.env, else ../.env."""
    if dotenv is not None:
        return parse_dotenv(dotenv)
    for candidate in (Path(".env"), Path(__file__).resolve().parent.parent / ".env"):
        values = parse_dotenv(candidate)
        if values:
            return values
    return {}


@dataclass(frozen=True)
class Settings:
    """Everything the application needs to wire itself up."""

    database_url: str | None
    worker_id: str
    timer_stale_seconds: int
    timer_max_attempts: int
    #: PER-07: how long a history ctx snapshot is kept before it is redacted.
    #: None disables redaction entirely (snapshots are then kept forever).
    history_retention_days: int | None = None
    #: T-01: the schema every table (and alembic_version) lives in. `public`
    #: when unset. SQLite ignores it.
    schema: str | None = None
    #: SEC-05 / D-02: dotted field paths masked in stored snapshots.
    mask_fields: tuple[str, ...] = ()
    mask_marker: str = "***"
    mask_hash: bool = False

    @property
    def has_database(self) -> bool:
        return bool(self.database_url)

    def db_config(self) -> DBConfig:
        """The connection config, parsed from DATABASE_URL."""
        if not self.database_url:
            return DBConfig(driver="sqlite", database=":memory:", schema=self.schema)
        return DBConfig.from_url(self.database_url, schema=self.schema)


def load_settings(
    *,
    dotenv: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Read settings. The real environment wins over the .env file.

    environ is injectable so a test does not have to touch os.environ.
    """
    env = dict(os.environ if environ is None else environ)
    file_values = _discover(dotenv=dotenv)

    def get(name: str, default: str | None = None) -> str | None:
        value = env.get(name)
        if value is None or value == "":
            value = file_values.get(name)
        if value is None or value == "":
            return default
        return value

    # PER-07: 0 (or unset with an explicit "off") means keep snapshots forever.
    raw_retention = get("WORKFLOW_HISTORY_RETENTION_DAYS", "0")
    retention_days: int | None
    try:
        parsed = int(raw_retention or 0)
    except ValueError:
        parsed = 0
    retention_days = parsed if parsed > 0 else None

    # SEC-05 / D-02: comma-separated dotted paths, e.g. "ssn,candidate.email".
    raw_mask = get("WORKFLOW_MASK_FIELDS", "") or ""
    mask_fields = tuple(part.strip() for part in raw_mask.split(",") if part.strip())
    mask_marker = get("WORKFLOW_MASK_MARKER", "***") or "***"
    mask_hash = (get("WORKFLOW_MASK_HASH", "0") or "0").strip().lower() in ("1", "true", "yes")

    return Settings(
        database_url=get("DATABASE_URL"),
        worker_id=get("WORKFLOW_WORKER_ID", "scheduler-1") or "scheduler-1",
        timer_stale_seconds=int(get("WORKFLOW_TIMER_STALE_SECONDS", "300") or 300),
        timer_max_attempts=int(get("WORKFLOW_TIMER_MAX_ATTEMPTS", "3") or 3),
        history_retention_days=retention_days,
        schema=(get("WORKFLOW_SCHEMA") or None),
        mask_fields=mask_fields,
        mask_marker=mask_marker,
        mask_hash=mask_hash,
    )
