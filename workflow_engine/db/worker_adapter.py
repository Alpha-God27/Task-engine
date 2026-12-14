"""Worker Database Adapter (Adapter Pattern for background & scheduler workers).

This adapter wraps a DatabaseAdapter to provide specialized database operations
required by workflow workers (TIM-06, TIM-08, TIM-09, PER-03):
- Row-level lock acquisition with SKIP LOCKED semantics across concurrent workers
- Executing worker tasks inside managed transactional boundaries
- Recording failed execution attempts outside of rolled-back transactions (PER-03)
- Heartbeat and stale task reclamation
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol, TypeVar, runtime_checkable

from workflow_engine.db.adapter import DatabaseAdapter, Transaction
from workflow_engine.db.errors import DatabaseError

T = TypeVar("T")


@dataclass(frozen=True)
class DueTimer:
    """Represents a timer row claimed by a worker."""

    timer_id: str
    instance_id: str
    workflow: str
    workflow_version: int
    from_state: str
    state_entry: str  # Token for staleness guard (TIM-07)
    due_at: datetime
    attempts: int
    max_attempts: int


@runtime_checkable
class WorkerDatabasePort(Protocol):
    """Port for worker-specific database operations."""

    @property
    def worker_id(self) -> str:
        """Unique identifier for this worker instance."""
        ...

    def claim_due_timers(self, limit: int = 10, *, due_before: datetime | None = None) -> list[DueTimer]:
        """Claim up to `limit` due timers using SKIP LOCKED semantics (TIM-06)."""
        ...

    def complete_timer(self, timer_id: str, *, tx: Transaction | None = None) -> None:
        """Mark a claimed timer as successfully executed and completed."""
        ...

    def fail_timer(
        self,
        timer_id: str,
        error: str,
        *,
        next_retry_at: datetime | None = None,
        tx: Transaction | None = None,
    ) -> None:
        """Record timer failure, scheduling retry or marking final failed (TIM-09)."""
        ...

    def record_failed_attempt(
        self,
        *,
        instance_id: str,
        workflow: str,
        version: int,
        from_state: str,
        udf_name: str | None = None,
        error: str,
        details: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> str:
        """PER-03: Store a failed transition or timer attempt OUTSIDE the rolled-back
        main transaction so audit logs are never lost.
        """
        ...

    def run_in_worker_transaction(self, fn: Callable[[Transaction], T]) -> T:
        """Run a unit of work inside a managed worker transaction."""
        ...

    def heartbeat(self) -> None:
        """Update worker liveness timestamp."""
        ...

    def release_stale_timers(self, timeout_seconds: float = 300.0) -> int:
        """Reset in-progress timers claimed by crashed workers."""
        ...


class WorkerDBAdapter:
    """Concrete Worker Database Adapter implementing WorkerDatabasePort.

    Adapts any DatabaseAdapter (Postgres, SQLite) for worker execution.
    """

    def __init__(self, db: DatabaseAdapter, worker_id: str | None = None) -> None:
        self._db = db
        self._worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def db(self) -> DatabaseAdapter:
        return self._db

    def claim_due_timers(self, limit: int = 10, *, due_before: datetime | None = None) -> list[DueTimer]:
        """Claim due timers using SKIP LOCKED semantics on PostgreSQL or atomic update
        on SQLite.
        """
        now = due_before or datetime.now(timezone.utc)
        claimed: list[DueTimer] = []

        if self._db.dialect == "postgresql":
            # Real PostgreSQL with FOR UPDATE SKIP LOCKED (TIM-06)
            sql = """
                UPDATE state_timer
                SET status = 'in_progress',
                    claimed_by = :worker_id,
                    claimed_at = :now,
                    attempts = attempts + 1
                WHERE id IN (
                    SELECT id FROM state_timer
                    WHERE status = 'pending' AND due_at <= :now
                    ORDER BY due_at ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, instance_id, workflow, workflow_version, from_state,
                          state_entry, due_at, attempts, max_attempts;
            """
            rows = self._db.fetch_all(sql, {"worker_id": self._worker_id, "now": now, "limit": limit})
            for r in rows:
                claimed.append(DueTimer(
                    timer_id=str(r["id"]),
                    instance_id=str(r["instance_id"]),
                    workflow=str(r["workflow"]),
                    workflow_version=int(r["workflow_version"]),
                    from_state=str(r["from_state"]),
                    state_entry=str(r["state_entry"]),
                    due_at=r["due_at"] if isinstance(r["due_at"], datetime) else datetime.fromisoformat(str(r["due_at"])),
                    attempts=int(r["attempts"]),
                    max_attempts=int(r.get("max_attempts", 3)),
                ))
        else:
            # SQLite / fallback atomic leasing
            with self._db.transaction() as tx:
                select_sql = """
                    SELECT id, instance_id, workflow, workflow_version, from_state,
                           state_entry, due_at, attempts, max_attempts
                    FROM state_timer
                    WHERE status = 'pending' AND due_at <= :now
                    ORDER BY due_at ASC
                    LIMIT :limit;
                """
                candidates = tx.fetch_all(select_sql, {"now": now.isoformat(), "limit": limit})
                for c in candidates:
                    tid = str(c["id"])
                    update_sql = """
                        UPDATE state_timer
                        SET status = 'in_progress',
                            claimed_by = :worker_id,
                            claimed_at = :now,
                            attempts = attempts + 1
                        WHERE id = :id AND status = 'pending';
                    """
                    res = tx.execute(update_sql, {
                        "id": tid,
                        "worker_id": self._worker_id,
                        "now": now.isoformat(),
                    })
                    if res.rowcount > 0:
                        due = c["due_at"]
                        if not isinstance(due, datetime):
                            due = datetime.fromisoformat(str(due))
                        claimed.append(DueTimer(
                            timer_id=tid,
                            instance_id=str(c["instance_id"]),
                            workflow=str(c["workflow"]),
                            workflow_version=int(c["workflow_version"]),
                            from_state=str(c["from_state"]),
                            state_entry=str(c["state_entry"]),
                            due_at=due,
                            attempts=int(c["attempts"]) + 1,
                            max_attempts=int(c.get("max_attempts", 3)),
                        ))

        return claimed

    def complete_timer(self, timer_id: str, *, tx: Transaction | None = None) -> None:
        """Mark a claimed timer as completed (TIM-02)."""
        now = datetime.now(timezone.utc)
        now_val = now if self._db.dialect == "postgresql" else now.isoformat()
        sql = """
            UPDATE state_timer
            SET status = 'completed',
                completed_at = :now
            WHERE id = :id AND claimed_by = :worker_id;
        """
        params = {"now": now_val, "id": timer_id, "worker_id": self._worker_id}
        if tx is not None:
            tx.execute(sql, params)
        else:
            self._db.execute(sql, params)

    def fail_timer(
        self,
        timer_id: str,
        error: str,
        *,
        next_retry_at: datetime | None = None,
        tx: Transaction | None = None,
    ) -> None:
        """Mark timer failed or schedule retry (TIM-09)."""
        now = datetime.now(timezone.utc)
        now_val = now if self._db.dialect == "postgresql" else now.isoformat()

        if next_retry_at:
            retry_val = next_retry_at if self._db.dialect == "postgresql" else next_retry_at.isoformat()
            sql = """
                UPDATE state_timer
                SET status = 'pending',
                    due_at = :due_at,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    last_error = :error,
                    updated_at = :now
                WHERE id = :id AND claimed_by = :worker_id;
            """
            params = {"due_at": retry_val, "error": error, "now": now_val, "id": timer_id, "worker_id": self._worker_id}
        else:
            sql = """
                UPDATE state_timer
                SET status = 'failed',
                    last_error = :error,
                    failed_at = :now,
                    updated_at = :now
                WHERE id = :id AND claimed_by = :worker_id;
            """
            params = {"error": error, "now": now_val, "id": timer_id, "worker_id": self._worker_id}

        if tx is not None:
            tx.execute(sql, params)
        else:
            self._db.execute(sql, params)

    def record_failed_attempt(
        self,
        *,
        instance_id: str,
        workflow: str,
        version: int,
        from_state: str,
        udf_name: str | None = None,
        error: str,
        details: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> str:
        """PER-03: Insert a failed attempt record outside of the rolled-back
        main business transaction. Uses autocommit / separate transaction scope.
        """
        attempt_id = f"fail-{uuid.uuid4().hex[:12]}"
        timestamp = at or datetime.now(timezone.utc)
        ts_val = timestamp if self._db.dialect == "postgresql" else timestamp.isoformat()
        details_json = json.dumps(details or {})

        sql = """
            INSERT INTO failed_attempt (
                id, instance_id, workflow, workflow_version, from_state,
                udf_name, error_message, details, worker_id, occurred_at
            ) VALUES (
                :id, :instance_id, :workflow, :version, :from_state,
                :udf_name, :error, :details, :worker_id, :occurred_at
            );
        """
        params = {
            "id": attempt_id,
            "instance_id": instance_id,
            "workflow": workflow,
            "version": version,
            "from_state": from_state,
            "udf_name": udf_name,
            "error": error,
            "details": details_json,
            "worker_id": self._worker_id,
            "occurred_at": ts_val,
        }
        # Explicitly outside any active caller transaction
        self._db.execute(sql, params)
        return attempt_id

    def run_in_worker_transaction(self, fn: Callable[[Transaction], T]) -> T:
        """Execute the worker function inside a database transaction."""
        with self._db.transaction() as tx:
            return fn(tx)

    def heartbeat(self) -> None:
        """Register worker heartbeat in worker_heartbeat table if present."""
        now = datetime.now(timezone.utc)
        now_val = now if self._db.dialect == "postgresql" else now.isoformat()
        sql = """
            INSERT INTO worker_heartbeat (worker_id, last_heartbeat)
            VALUES (:worker_id, :now)
            ON CONFLICT (worker_id) DO UPDATE SET last_heartbeat = :now;
        """
        try:
            self._db.execute(sql, {"worker_id": self._worker_id, "now": now_val})
        except DatabaseError:
            # If heartbeat table doesn't exist yet, non-fatal
            pass

    def release_stale_timers(self, timeout_seconds: float = 300.0) -> int:
        """Re-arm timers claimed by dead workers exceeding timeout_seconds."""
        now = datetime.now(timezone.utc)
        stale_cutoff = datetime.fromtimestamp(now.timestamp() - timeout_seconds, tz=timezone.utc)
        cutoff_val = stale_cutoff if self._db.dialect == "postgresql" else stale_cutoff.isoformat()
        now_val = now if self._db.dialect == "postgresql" else now.isoformat()

        sql = """
            UPDATE state_timer
            SET status = 'pending',
                claimed_by = NULL,
                claimed_at = NULL,
                updated_at = :now
            WHERE status = 'in_progress' AND claimed_at < :cutoff;
        """
        res = self._db.execute(sql, {"cutoff": cutoff_val, "now": now_val})
        return res.rowcount
