# Changelog

## 0.1.0

First public release, published on PyPI as `task-engine-py`; the import package is
`task_engine` and the command is `task-engine`.

- Validated JSON workflow definitions, published immutably per version.
- UDF-driven transitions with manual, timer and child-event triggers.
- Parent/child hierarchies with cascading child-event propagation.
- Durable timers, idempotency keys, append-only history and retention redaction.
- SQLite, PostgreSQL and in-memory adapters; schema isolation via `--schema`.
- `run_id` scoping, field masking, metrics and structured fire logs.
