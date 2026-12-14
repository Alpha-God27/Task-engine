"""SQL adapter for instances.InstanceStore (INS-01..07, TRN-04..06).

The SQL is dialect-neutral: PostgreSQL and SQLite share this store (the adapter
underneath handles parameters and locking). The class is named `SqlInstanceStore`
because it is not PostgreSQL-specific; `PostgresInstanceStore` remains as a
deprecated alias for one minor release.

Must pass instances.contract.InstanceStoreContract exactly like the in-memory
adapter. The important difference is TRN-05: here the transaction really is the
database's, so a rollback is a ROLLBACK, and the UDF runs inside it.

Timestamps are stored as ISO-8601 text so the schema can be shared with SQLite.
ctx is JSON text. Everything is UTC (TIM-10).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from workflow_engine.db.adapter import DatabaseAdapter, Transaction
from workflow_engine.db.time_text import parse_text, utc_text_or_none
from workflow_engine.db.errors import ConstraintViolationError
from workflow_engine.instances.errors import (
    ConcurrencyConflict,
    DefinitionVersionMissing,
    DuplicateInstance,
    InstanceNotFound,
    InvalidInstance,
    ParentNotFound,
)
from workflow_engine.instances.model import HistoryEntry, Instance, freeze
from workflow_engine.instances.store import EffectRecord, FailedAttempt, InstanceFilter, Page
_INSTANCE_COLUMNS = (
    "id, workflow, workflow_version, state, ctx, parent_id, relation, "
    "state_entered_at, created_at, updated_at, "
    "completed, completed_at, completion_reason, run_id, entry_seq"
)


# TIM-10: one canonical UTC text form, so comparisons and ordering are sound.
_iso = utc_text_or_none
_parse = parse_text


def _json(value: Any) -> str:
    return json.dumps(_plain(value), sort_keys=True)


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _row_to_instance(row: Mapping[str, Any]) -> Instance:
    ctx = row["ctx"]
    if isinstance(ctx, (str, bytes)):
        ctx = json.loads(ctx)
    return Instance(
        id=str(row["id"]),
        workflow=str(row["workflow"]),
        workflow_version=int(row["workflow_version"]),
        state=str(row["state"]),
        ctx=freeze(ctx),
        parent_id=row["parent_id"],
        relation=row["relation"],
        state_entered_at=_parse(row["state_entered_at"]),
        created_at=_parse(row["created_at"]),
        updated_at=_parse(row["updated_at"]),
        # SEC-06: which run this instance belongs to (None when not scoped)
        run_id=row["run_id"] if "run_id" in row.keys() else None,
        # TIM-07: the entry counter that makes the staleness token unambiguous
        entry_seq=int(row["entry_seq"]) if "entry_seq" in row.keys() else 0,
        # PER-02: finished is a flag on the row, not an absence of the row
        completed=bool(row.get("completed") or False),
        completed_at=_parse(row.get("completed_at")),
        completion_reason=row.get("completion_reason"),
    )


def _row_to_history(row: Mapping[str, Any]) -> HistoryEntry:
    ctx = row["ctx"]
    if isinstance(ctx, (str, bytes)):
        ctx = json.loads(ctx)
    raw_inputs = row["inputs"] if "inputs" in row.keys() else None
    inputs = raw_inputs
    if isinstance(inputs, (str, bytes)):
        inputs = json.loads(inputs)
    return HistoryEntry(
        instance_id=str(row["instance_id"]),
        from_state=row["from_state"],
        to_state=str(row["to_state"]),
        trigger=str(row["trigger_name"]),
        actor=str(row["actor"]),
        ctx=freeze(ctx),
        at=_parse(row["occurred_at"]),
        action=row["action"],
        udf=row["udf"],
        idempotency_key=row["idempotency_key"],
        inputs=freeze(inputs) if inputs is not None else None,
        run_id=row["run_id"] if "run_id" in row.keys() else None,
        redacted=bool(row["ctx_redacted"]) if "ctx_redacted" in row.keys() else False,
    )


class PostgresTransaction:
    """TRN-05: the real transactional scope."""

    def __init__(self, tx: Transaction) -> None:
        self._tx = tx

    def get_instance(self, instance_id: str) -> Instance | None:
        row = self._tx.fetch_one(
            f"SELECT {_INSTANCE_COLUMNS} FROM workflow_instance WHERE id = :id",
            {"id": instance_id},
        )
        return _row_to_instance(row) if row else None

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        sql = f"SELECT {_INSTANCE_COLUMNS} FROM workflow_instance WHERE parent_id = :pid"
        params: dict[str, Any] = {"pid": instance_id}
        if relation is not None:
            sql += " AND relation = :relation"
            params["relation"] = relation
        sql += " ORDER BY created_at, id"
        return [_row_to_instance(r) for r in self._tx.fetch_all(sql, params)]

    def update_state(
        self,
        instance_id: str,
        *,
        expected_state: str,
        new_state: str,
        ctx: Mapping[str, Any],
        at: datetime,
        completed: bool = False,
        completion_reason: str | None = None,
    ) -> Instance:
        """Guarded by the current state, which is what makes PAR-12 fire once.

        PER-02: `completed` flags the row when the new state is an end state; the
        row is never removed.

        SEC-06: run_id is deliberately NOT in the SET list. It is identity, fixed
        when the instance was created, so a move cannot move a row between runs.

        TIM-07: entry_seq IS incremented here. Every entry into a state gets a new
        number, which is what makes the staleness token unambiguous even when two
        moves share a timestamp.
        """
        result = self._tx.execute(
            "UPDATE workflow_instance SET state = :new, ctx = :ctx, "
            "state_entered_at = :at, updated_at = :at, entry_seq = entry_seq + 1, "
            "completed = CASE WHEN :completed THEN TRUE ELSE completed END, "
            "completed_at = CASE WHEN :completed THEN :at ELSE completed_at END, "
            "completion_reason = CASE WHEN :completed THEN :reason ELSE completion_reason END "
            "WHERE id = :id AND state = :expected",
            {
                "new": new_state,
                "ctx": _json(ctx),
                "at": _iso(at),
                "id": instance_id,
                "expected": expected_state,
                "completed": completed,
                "reason": completion_reason,
            },
        )
        if result.rowcount == 0:
            row = self._tx.fetch_one(
                "SELECT state FROM workflow_instance WHERE id = :id", {"id": instance_id}
            )
            if row is None:
                raise InstanceNotFound(instance_id)
            raise ConcurrencyConflict(instance_id, expected_state, str(row["state"]))
        moved = self.get_instance(instance_id)
        assert moved is not None
        return moved

    def replace_instance(self, instance: Instance) -> None:
        current = self.get_instance(instance.id)
        if current is None:
            raise InstanceNotFound(instance.id)
        if current.state != instance.state:
            raise InvalidInstance(
                "replace_instance cannot change the state; use update_state"
            )
        # SEC-06: run_id is identity, not metadata. A caller that built the record
        # by hand and forgot it must not silently move the instance out of its run.
        if instance.run_id is None and current.run_id is not None:
            instance = Instance(
                id=instance.id,
                workflow=instance.workflow,
                workflow_version=instance.workflow_version,
                state=instance.state,
                ctx=instance.ctx,
                parent_id=instance.parent_id,
                relation=instance.relation,
                state_entered_at=instance.state_entered_at,
                created_at=instance.created_at,
                updated_at=instance.updated_at,
                run_id=current.run_id,
                # TIM-07: identity of the current visit; never rewritten here
                entry_seq=current.entry_seq,
                completed=instance.completed,
                completed_at=instance.completed_at,
                completion_reason=instance.completion_reason,
            )
        self._tx.execute(
            "UPDATE workflow_instance SET ctx = :ctx, parent_id = :parent_id, "
            "relation = :relation, updated_at = :updated_at WHERE id = :id",
            {
                "ctx": _json(instance.ctx),
                "parent_id": instance.parent_id,
                "relation": instance.relation,
                "updated_at": _iso(instance.updated_at),
                "id": instance.id,
            },
        )

    def append_history(self, entry: HistoryEntry) -> None:
        self._tx.execute(
            "INSERT INTO instance_history "
            "(instance_id, from_state, to_state, trigger_name, action, udf, actor, "
            " idempotency_key, ctx, occurred_at, inputs, run_id) "
            "VALUES (:instance_id, :from_state, :to_state, :trigger_name, :action, :udf, "
            " :actor, :idempotency_key, :ctx, :occurred_at, :inputs, :run_id)",
            {
                "instance_id": entry.instance_id,
                "from_state": entry.from_state,
                "to_state": entry.to_state,
                "trigger_name": entry.trigger,
                "action": entry.action,
                "udf": entry.udf,
                "actor": entry.actor,
                "idempotency_key": entry.idempotency_key,
                "ctx": _json(entry.ctx),
                "occurred_at": _iso(entry.at),
                "inputs": _json(entry.inputs) if entry.inputs is not None else None,
                "run_id": entry.run_id,
            },
        )

    def record_effects(self, effects: Sequence[EffectRecord]) -> None:
        for effect in effects:
            self._tx.execute(
                "INSERT INTO effect_outbox (key, kind, payload, created_at) "
                "VALUES (:key, :kind, :payload, :created_at) "
                "ON CONFLICT (key) DO NOTHING",
                {
                    "key": effect.key,
                    "kind": effect.kind,
                    "payload": _json(effect.payload),
                    "created_at": _iso(datetime.now().astimezone()),
                },
            )

    def find_by_idempotency_key(self, instance_id: str, key: str) -> HistoryEntry | None:
        row = self._tx.fetch_one(
            "SELECT * FROM instance_history "
            "WHERE instance_id = :instance_id AND idempotency_key = :key LIMIT 1",
            {"instance_id": instance_id, "key": key},
        )
        return _row_to_history(row) if row else None


class SqlInstanceStore:
    """An InstanceStore backed by workflow_instance + instance_history."""

    def __init__(self, db: DatabaseAdapter) -> None:
        self._db = db
        self._failed: list[FailedAttempt] = []
        self._effects: list[EffectRecord] = []

    @property
    def db(self) -> DatabaseAdapter:
        return self._db

    # ---------------------------------------------------------------- TRN-05
    @contextmanager
    def transaction(self) -> Iterator[PostgresTransaction]:
        with self._db.transaction() as tx:
            yield PostgresTransaction(tx)

    # ---------------------------------------------------------------- writes
    def insert_instance(self, instance: Instance, *, history: HistoryEntry) -> None:
        try:
            with self._db.transaction() as tx:
                if instance.parent_id is not None:
                    parent = tx.fetch_one(
                        "SELECT id FROM workflow_instance WHERE id = :id",
                        {"id": instance.parent_id},
                    )
                    if parent is None:
                        raise ParentNotFound(instance.parent_id)
                tx.execute(
                    f"INSERT INTO workflow_instance ({_INSTANCE_COLUMNS}) VALUES "
                    "(:id, :workflow, :workflow_version, :state, :ctx, :parent_id, "
                    " :relation, :state_entered_at, :created_at, :updated_at, "
                    " :completed, :completed_at, :completion_reason, :run_id, :entry_seq)",
                    {
                        "id": instance.id,
                        "workflow": instance.workflow,
                        "workflow_version": instance.workflow_version,
                        "state": instance.state,
                        "ctx": _json(instance.ctx),
                        "parent_id": instance.parent_id,
                        "relation": instance.relation,
                        "state_entered_at": _iso(instance.state_entered_at),
                        "created_at": _iso(instance.created_at),
                        "updated_at": _iso(instance.updated_at),
                        # PER-02: an instance created directly in an end state is
                        # finished from the start, so the flag must round-trip here too
                        "completed": instance.completed,
                        "completed_at": _iso(instance.completed_at),
                        "completion_reason": instance.completion_reason,
                        # SEC-06: the run this instance belongs to
                        "run_id": instance.run_id,
                        # TIM-07: creation is the first entry into a state
                        "entry_seq": instance.entry_seq,
                    },
                )
                PostgresTransaction(tx).append_history(history)
        except ConstraintViolationError as exc:
            # Two different foreign keys can fail here, and they mean different
            # things to the caller:
            #   workflow_instance_definition  the pinned definition version is missing
            #   workflow_instance_parent...   the parent instance is missing
            # Matching on the bare word "foreign" (which appears in EVERY FK error)
            # reported a missing definition as "parent '?' not found", which sends a
            # caller looking in entirely the wrong place.
            text = str(exc)
            lowered = text.lower()
            if "workflow_instance_definition" in text or "definition" in lowered:
                raise DefinitionVersionMissing(
                    instance.workflow, instance.workflow_version
                ) from exc
            if "workflow_instance_parent" in text or "parent" in lowered:
                raise ParentNotFound(instance.parent_id or "?") from exc
            raise DuplicateInstance(instance.id) from exc

    def append_history(self, entry: HistoryEntry) -> None:
        with self._db.transaction() as tx:
            PostgresTransaction(tx).append_history(entry)

    def redact_history_ctx(self, *, older_than: datetime, limit: int | None = None) -> int:
        """PER-07: clear ctx on rows older than `older_than`, keep everything else.

        Only ctx, ctx_redacted and ctx_redacted_at change. The append-only
        trigger permits exactly this transition and refuses any other UPDATE.
        """
        sql = (
            "UPDATE instance_history "
            "SET ctx = '{}', ctx_redacted = :true, ctx_redacted_at = :now "
            "WHERE ctx_redacted = :false AND occurred_at < :cutoff"
        )
        params: dict[str, Any] = {
            "true": True,
            "false": False,
            "now": _iso(datetime.now(timezone.utc)),
            "cutoff": _iso(older_than),
        }
        if limit is not None:
            sql += " AND id IN (SELECT id FROM instance_history "
            sql += "WHERE ctx_redacted = :false AND occurred_at < :cutoff "
            sql += "ORDER BY occurred_at LIMIT :limit)"
            params["limit"] = limit
        result = self._db.execute(sql, params)
        return result.rowcount

    def record_failed_attempt(self, attempt: FailedAttempt) -> None:
        """PER-03: deliberately its own connection scope, outside any rollback."""
        self._db.execute(
            "INSERT INTO failed_attempt "
            "(id, instance_id, workflow, workflow_version, from_state, action, udf, "
            " actor, error_message, details, idempotency_key, occurred_at, run_id) "
            "VALUES (:id, :instance_id, :workflow, :workflow_version, :from_state, "
            " :action, :udf, :actor, :error_message, :details, :idempotency_key, "
            " :occurred_at, :run_id)",
            {
                "id": f"fail-{attempt.at.timestamp()}-{attempt.instance_id}"[:64],
                "instance_id": attempt.instance_id,
                "workflow": attempt.workflow,
                "workflow_version": attempt.workflow_version,
                "from_state": attempt.from_state,
                "action": attempt.action,
                "udf": attempt.udf,
                "actor": attempt.actor,
                "error_message": attempt.error,
                "details": _json(attempt.details),
                "idempotency_key": attempt.idempotency_key,
                "occurred_at": _iso(attempt.at),
                # SEC-06: a failure is attributable to the run that caused it
                "run_id": attempt.run_id,
            },
        )
        self._failed.append(attempt)

    @property
    def failed_attempts(self) -> list[FailedAttempt]:
        rows = self._db.fetch_all(
            "SELECT * FROM failed_attempt ORDER BY occurred_at, id"
        )
        return [
            FailedAttempt(
                instance_id=str(r["instance_id"]),
                workflow=str(r["workflow"]),
                workflow_version=int(r["workflow_version"]),
                from_state=str(r["from_state"]),
                action=r["action"],
                udf=r["udf"],
                actor=str(r["actor"]),
                error=str(r["error_message"]),
                at=_parse(r["occurred_at"]),
                idempotency_key=r["idempotency_key"],
                details=json.loads(r["details"]),
                run_id=r["run_id"] if "run_id" in r.keys() else None,
            )
            for r in rows
        ]

    def list_failed_attempts(self, *, run_id: str | None = None) -> list[FailedAttempt]:
        """SEC-06: failures across instances, optionally one run only."""
        sql = "SELECT * FROM failed_attempt"
        params: dict[str, Any] = {}
        if run_id is not None:
            sql += " WHERE run_id = :run_id"
            params["run_id"] = run_id
        sql += " ORDER BY occurred_at, id"
        rows = self._db.fetch_all(sql, params)
        return [
            FailedAttempt(
                instance_id=str(r["instance_id"]),
                workflow=str(r["workflow"]),
                workflow_version=int(r["workflow_version"]),
                from_state=str(r["from_state"]),
                action=r["action"],
                udf=r["udf"],
                actor=str(r["actor"]),
                error=str(r["error_message"]),
                at=_parse(r["occurred_at"]),
                idempotency_key=r["idempotency_key"],
                details=json.loads(r["details"]),
                run_id=r["run_id"] if "run_id" in r.keys() else None,
            )
            for r in rows
        ]

    @property
    def effects(self) -> list[EffectRecord]:
        rows = self._db.fetch_all(
            "SELECT key, kind, payload FROM effect_outbox ORDER BY created_at, key"
        )
        return [
            EffectRecord(
                kind=str(r["kind"]),
                payload=freeze(json.loads(r["payload"])),
                key=str(r["key"]),
            )
            for r in rows
        ]

    # ---------------------------------------------------------------- reads
    def get_instance(self, instance_id: str) -> Instance | None:
        row = self._db.fetch_one(
            f"SELECT {_INSTANCE_COLUMNS} FROM workflow_instance WHERE id = :id",
            {"id": instance_id},
        )
        return _row_to_instance(row) if row else None

    def get_history(self, instance_id: str) -> list[HistoryEntry]:
        rows = self._db.fetch_all(
            "SELECT * FROM instance_history WHERE instance_id = :id ORDER BY id",
            {"id": instance_id},
        )
        return [_row_to_history(r) for r in rows]

    def list_history(
        self, *, run_id: str | None = None, limit: int | None = None, offset: int = 0
    ) -> list[HistoryEntry]:
        """SEC-06: history rows across instances, optionally one run only.

        Without `run_id` this is the whole audit log; with it, exactly one run.
        """
        sql = "SELECT * FROM instance_history"
        params: dict[str, Any] = {}
        if run_id is not None:
            sql += " WHERE run_id = :run_id"
            params["run_id"] = run_id
        sql += " ORDER BY occurred_at, id"
        if limit is not None:
            sql += " LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = offset
        elif offset:
            sql += " OFFSET :offset"
            params["offset"] = offset
        return [_row_to_history(r) for r in self._db.fetch_all(sql, params)]

    def get_children(self, instance_id: str, relation: str | None = None) -> list[Instance]:
        sql = f"SELECT {_INSTANCE_COLUMNS} FROM workflow_instance WHERE parent_id = :pid"
        params: dict[str, Any] = {"pid": instance_id}
        if relation is not None:
            sql += " AND relation = :relation"
            params["relation"] = relation
        sql += " ORDER BY created_at, id"
        return [_row_to_instance(r) for r in self._db.fetch_all(sql, params)]

    def list_instances(
        self, flt: InstanceFilter, *, limit: int | None = None, offset: int = 0
    ) -> Page:
        where, params = [], {}
        if flt.workflow is not None:
            where.append("workflow = :workflow")
            params["workflow"] = flt.workflow
        if flt.version is not None:
            where.append("workflow_version = :version")
            params["version"] = flt.version
        if flt.state is not None:
            where.append("state = :state")
            params["state"] = flt.state
        if flt.parent_id is not None:
            where.append("parent_id = :parent_id")
            params["parent_id"] = flt.parent_id
        if flt.relation is not None:
            where.append("relation = :relation")
            params["relation"] = flt.relation
        if flt.states:
            placeholders = ", ".join(f":s{i}" for i in range(len(flt.states)))
            where.append(f"state IN ({placeholders})")
            params.update({f"s{i}": s for i, s in enumerate(flt.states)})
        if flt.run_id is not None:
            where.append("run_id = :run_id")
            params["run_id"] = flt.run_id

        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total_row = self._db.fetch_one(
            "SELECT COUNT(*) AS n FROM workflow_instance" + clause, params
        )
        total = int(total_row["n"]) if total_row else 0

        sql = f"SELECT {_INSTANCE_COLUMNS} FROM workflow_instance{clause} ORDER BY created_at, id"
        page_params = dict(params)
        if limit is not None:
            sql += " LIMIT :limit OFFSET :offset"
            page_params["limit"] = limit
            page_params["offset"] = offset
        elif offset:
            sql += " OFFSET :offset"
            page_params["offset"] = offset

        rows = self._db.fetch_all(sql, page_params)
        return Page(
            items=tuple(_row_to_instance(r) for r in rows),
            total=total,
            limit=limit,
            offset=offset,
        )

    def get_instances(self, ids: Sequence[str]) -> list[Instance]:
        if not ids:
            return []
        placeholders = ", ".join(f":i{n}" for n in range(len(ids)))
        rows = self._db.fetch_all(
            f"SELECT {_INSTANCE_COLUMNS} FROM workflow_instance WHERE id IN ({placeholders})",
            {f"i{n}": v for n, v in enumerate(ids)},
        )
        by_id = {str(r["id"]): _row_to_instance(r) for r in rows}
        return [by_id[i] for i in ids if i in by_id]

    def find_by_idempotency_key(self, instance_id: str, key: str) -> HistoryEntry | None:
        row = self._db.fetch_one(
            "SELECT * FROM instance_history "
            "WHERE instance_id = :instance_id AND idempotency_key = :key LIMIT 1",
            {"instance_id": instance_id, "key": key},
        )
        return _row_to_history(row) if row else None

    # ---------------------------------------------------------------- OPS-02
    def metrics(self, now: datetime) -> dict[str, Any]:
        """Index-backed aggregates for `engine.metrics()`.

        Three GROUP BY queries, each served by the indexes added in migration
        0008. Time-in-state excludes finished instances, so a long-finished row
        does not dominate the age.
        """
        from workflow_engine.instances.metrics import bucket_for, empty_buckets

        counts: dict[str, dict[str, int]] = {}
        for row in self._db.fetch_all(
            "SELECT workflow, state, COUNT(*) AS n FROM workflow_instance "
            "GROUP BY workflow, state"
        ):
            counts.setdefault(str(row["workflow"]), {})[str(row["state"])] = int(row["n"])

        time_in: dict[str, dict[str, dict[str, Any]]] = {}
        for row in self._db.fetch_all(
            "SELECT workflow, state, state_entered_at FROM workflow_instance "
            "WHERE COALESCE(completed, :false) = :false",
            {"false": False},
        ):
            entered = _parse(row["state_entered_at"])
            if entered is None:
                continue
            age = max(0.0, (now - entered).total_seconds())
            workflow, state = str(row["workflow"]), str(row["state"])
            entry = time_in.setdefault(workflow, {}).setdefault(
                state, {"oldest_seconds": age, "buckets": empty_buckets()}
            )
            entry["oldest_seconds"] = max(entry["oldest_seconds"], age)
            entry["buckets"][bucket_for(age)] += 1

        failed: dict[str, dict[str, int]] = {}
        for row in self._db.fetch_all(
            "SELECT workflow, COALESCE(udf, '') AS udf, COUNT(*) AS n "
            "FROM failed_attempt GROUP BY workflow, COALESCE(udf, '')"
        ):
            failed.setdefault(str(row["workflow"]), {})[str(row["udf"])] = int(row["n"])

        return {
            "instances_by_workflow_and_state": counts,
            "time_in_state": time_in,
            "failed_attempts": failed,
        }


def __getattr__(name: str):
    """T-12: the old dialect-specific name is a deprecated alias."""
    if name == "PostgresInstanceStore":
        import warnings

        warnings.warn(
            "PostgresInstanceStore is deprecated; use SqlInstanceStore",
            DeprecationWarning, stacklevel=2,
        )
        return SqlInstanceStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
