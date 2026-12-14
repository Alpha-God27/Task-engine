"""SQL adapter for instances.TimerStore (TIM-05..TIM-12).

On PostgreSQL the claim uses FOR UPDATE SKIP LOCKED (TIM-06): several scheduler
processes can claim at the same time and each gets a disjoint set, with no
application-level locking and no double firing. SQLite has no such clause and
uses one atomic UPDATE ... RETURNING instead, so the store is dialect-neutral
(`SqlTimerStore`); `PostgresTimerStore` remains as a deprecated alias.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from workflow_engine.db.adapter import DatabaseAdapter
from workflow_engine.db.time_text import parse_text, utc_text_or_none
from workflow_engine.instances.timers import Timer, TimerStatus

_COLUMNS = (
    "id, instance_id, workflow, workflow_version, from_state, state_entry, due_at, "
    "status, attempts, max_attempts, last_error, claimed_by, claimed_at, "
    "completed_at, failed_at, udf, targets"
)


# TIM-10 / TIM-12: one canonical UTC text form, so due_at ordering is sound.
_iso = utc_text_or_none
_parse = parse_text


def _row_to_timer(row: Mapping[str, Any]) -> Timer:
    targets = row["targets"]
    if isinstance(targets, (str, bytes)) and targets:
        targets = tuple(json.loads(targets))
    elif targets is None:
        targets = ()
    else:
        targets = tuple(targets)
    return Timer(
        id=str(row["id"]),
        instance_id=str(row["instance_id"]),
        workflow=str(row["workflow"]),
        workflow_version=int(row["workflow_version"]),
        from_state=str(row["from_state"]),
        state_entry=str(row["state_entry"]),
        due_at=_parse(row["due_at"]),
        status=TimerStatus(str(row["status"])),
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        last_error=row["last_error"],
        claimed_by=row["claimed_by"],
        claimed_at=_parse(row["claimed_at"]),
        completed_at=_parse(row["completed_at"]),
        failed_at=_parse(row["failed_at"]),
        udf=row["udf"],
        targets=targets,
    )


class SqlTimerStore:
    """A TimerStore backed by the state_timer table."""

    def __init__(self, db: DatabaseAdapter, *, max_attempts: int = 3) -> None:
        self._db = db
        self._max_attempts = max_attempts

    # ---------------------------------------------------------------- TIM-02
    def arm(self, timer: Timer) -> None:
        """TIM-02: one pending timer per (instance, state_entry, transition).

        A state may declare several timer transitions (remind after 2 days,
        auto-reject after 7). Each is its own timer, so the identity of a timer
        row is (instance, state_entry, udf): re-arming the SAME transition for the
        SAME visit is idempotent, while a DIFFERENT transition coexists.

        A timer being replaced is CANCELLED, never deleted. Rows are the audit
        trail: "a timer was armed and then superseded" is a fact worth keeping.
        """
        with self._db.transaction() as tx:
            tx.execute(
                "UPDATE state_timer "
                "SET status = 'cancelled', "
                "    last_error = 'superseded by a re-arm of the same transition' "
                "WHERE instance_id = :instance_id AND state_entry = :state_entry "
                "AND COALESCE(udf, '') = :udf "
                "AND status = 'pending' AND id <> :id",
                {
                    "instance_id": timer.instance_id,
                    "state_entry": timer.state_entry,
                    "udf": timer.udf or "",
                    "id": timer.id,
                },
            )
            tx.execute(
                "INSERT INTO state_timer (" + _COLUMNS + ") VALUES "
                "(:id, :instance_id, :workflow, :workflow_version, :from_state, "
                " :state_entry, :due_at, :status, :attempts, :max_attempts, :last_error, "
                " :claimed_by, :claimed_at, :completed_at, :failed_at, :udf, :targets) "
                "ON CONFLICT (id) DO UPDATE SET "
                " due_at = :due_at, status = :status, targets = :targets",
                {
                    "id": timer.id,
                    "instance_id": timer.instance_id,
                    "workflow": timer.workflow,
                    "workflow_version": timer.workflow_version,
                    "from_state": timer.from_state,
                    "state_entry": timer.state_entry,
                    "due_at": _iso(timer.due_at),
                    "status": timer.status.value,
                    "attempts": timer.attempts,
                    "max_attempts": timer.max_attempts or self._max_attempts,
                    "last_error": timer.last_error,
                    "claimed_by": timer.claimed_by,
                    "claimed_at": _iso(timer.claimed_at),
                    "completed_at": _iso(timer.completed_at),
                    "failed_at": _iso(timer.failed_at),
                    "udf": timer.udf,
                    "targets": json.dumps(list(timer.targets)) if timer.targets else None,
                },
            )

    def cancel_for_instance(self, instance_id: str, *, state_entry: str | None = None) -> int:
        sql = (
            "UPDATE state_timer SET status = 'cancelled' "
            "WHERE instance_id = :instance_id AND status = 'pending'"
        )
        params: dict[str, Any] = {"instance_id": instance_id}
        if state_entry is not None:
            sql += " AND state_entry = :state_entry"
            params["state_entry"] = state_entry
        return self._db.execute(sql, params).rowcount

    # ---------------------------------------------------------------- reads
    def get(self, timer_id: str) -> Timer | None:
        row = self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM state_timer WHERE id = :id", {"id": timer_id}
        )
        return _row_to_timer(row) if row else None

    def pending_for(self, instance_id: str) -> list[Timer]:
        rows = self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM state_timer "
            "WHERE instance_id = :id AND status = 'pending' ORDER BY due_at, id",
            {"id": instance_id},
        )
        return [_row_to_timer(r) for r in rows]

    # ---------------------------------------------------------------- TIM-06
    def claim_due(self, *, now: datetime, limit: int = 10, worker_id: str = "worker") -> list[Timer]:
        """TIM-06 / TIM-12: oldest due first, never handed to two workers.

        On PostgreSQL, `FOR UPDATE SKIP LOCKED` makes a second worker skip rows
        the first already has, instead of blocking or double-firing. SQLite has
        no such clause, so the same claim is expressed with a single atomic
        UPDATE ... RETURNING; SQLite serialises writers, and the `status =
        'pending'` predicate means only one claim can match each row anyway.
        """
        order_and_limit = (
            "  WHERE status = 'pending' AND due_at <= :now "
            "  ORDER BY due_at, id "
            "  LIMIT :limit "
        )
        if self._db.dialect == "sqlite":
            selector = order_and_limit
        else:
            selector = order_and_limit + "  FOR UPDATE SKIP LOCKED"

        rows = self._db.fetch_all(
            "UPDATE state_timer SET status = 'in_progress', claimed_by = :worker_id, "
            "claimed_at = :now, attempts = attempts + 1 "
            "WHERE id IN ("
            "  SELECT id FROM state_timer "
            + selector
            + ") "
            f"RETURNING {_COLUMNS}",
            {"worker_id": worker_id, "now": _iso(now), "limit": limit},
        )
        return [_row_to_timer(r) for r in rows]

    def complete(self, timer_id: str, *, at: datetime) -> None:
        self._db.execute(
            "UPDATE state_timer SET status = 'completed', completed_at = :at "
            "WHERE id = :id",
            {"at": _iso(at), "id": timer_id},
        )

    def fail(self, timer_id: str, *, error: str, retry_at: datetime | None, at: datetime) -> None:
        if retry_at is not None:
            self._db.execute(
                "UPDATE state_timer SET status = 'pending', due_at = :retry_at, "
                "last_error = :error, claimed_by = NULL, claimed_at = NULL "
                "WHERE id = :id",
                {"retry_at": _iso(retry_at), "error": error, "id": timer_id},
            )
        else:
            self._db.execute(
                "UPDATE state_timer SET status = 'failed', last_error = :error, "
                "failed_at = :at WHERE id = :id",
                {"error": error, "at": _iso(at), "id": timer_id},
            )

    def release_stale(self, *, before: datetime, at: datetime) -> int:
        return self._db.execute(
            "UPDATE state_timer SET status = 'pending', claimed_by = NULL, claimed_at = NULL "
            "WHERE status = 'in_progress' AND claimed_at < :before",
            {"before": _iso(before)},
        ).rowcount

    def due_count(self, *, now: datetime) -> int:
        row = self._db.fetch_one(
            "SELECT COUNT(*) AS n FROM state_timer WHERE status = 'pending' AND due_at <= :now",
            {"now": _iso(now)},
        )
        return int(row["n"]) if row else 0

    def failed(self) -> list[Timer]:
        rows = self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM state_timer WHERE status = 'failed' ORDER BY due_at, id"
        )
        return [_row_to_timer(r) for r in rows]

    # ---------------------------------------------------------------- OPS-02
    def metrics(self, now: datetime) -> dict[str, dict[str, int]]:
        """Timer counts by workflow: pending, overdue and failed."""
        pending: dict[str, int] = {}
        failed: dict[str, int] = {}
        for row in self._db.fetch_all(
            "SELECT workflow, status, COUNT(*) AS n FROM state_timer "
            "WHERE status IN ('pending', 'in_progress', 'failed') "
            "GROUP BY workflow, status"
        ):
            workflow = str(row["workflow"])
            if str(row["status"]) == "failed":
                failed[workflow] = int(row["n"])
            else:
                pending[workflow] = pending.get(workflow, 0) + int(row["n"])

        overdue: dict[str, int] = {}
        for row in self._db.fetch_all(
            "SELECT workflow, COUNT(*) AS n FROM state_timer "
            "WHERE status = 'pending' AND due_at <= :now GROUP BY workflow",
            {"now": _iso(now)},
        ):
            overdue[str(row["workflow"])] = int(row["n"])

        return {"pending": pending, "overdue": overdue, "failed": failed}


def __getattr__(name: str):
    """T-12: the old dialect-specific name is a deprecated alias."""
    if name == "PostgresTimerStore":
        import warnings

        warnings.warn(
            "PostgresTimerStore is deprecated; use SqlTimerStore",
            DeprecationWarning, stacklevel=2,
        )
        return SqlTimerStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
