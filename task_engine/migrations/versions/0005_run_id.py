"""SEC-06: a run id on every operational row, so runs never blend together.

Revision ID: 0005
Revises: 0004
Create Date: 2026-01-05

Without this, running the same example twice puts both executions into one pile
and `created_at` is the only thing telling them apart. It is on every history row
but never on a report, and neither ctx nor a timestamp is durable identity:
PER-07 retention can redact ctx, and a timestamp cannot answer "show me run 2".

So `run_id` is added to the rows a run produces:

  workflow_instance   the instance belongs to exactly one run
  instance_history    copied from the instance, so a report can read one run
  failed_attempt      a failure is attributable to the run that caused it
  effect_outbox       reserved for symmetry

`effect_outbox.run_id` is added but is NOT yet populated: an effect comes out of a
UDF's outcome, and threading the run through the handle is a separate change. It
is here so the column exists when that lands, rather than needing another
revision. Nothing reads it yet; do not assume an effect is attributable.

The other three are Nullable, because existing rows predate the column and a
caller that does not care about runs should not be forced to invent one. When a
caller does pass a run id, every row written on its behalf carries it, and
`list_instances(run_id=...)` / `list_history(run_id=...)` return exactly that run.

An index on (run_id, created_at) is the shape every run-scoped report uses.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("workflow_instance", sa.Column("run_id", sa.String(128)))
    op.add_column("instance_history", sa.Column("run_id", sa.String(128)))
    op.add_column("failed_attempt", sa.Column("run_id", sa.String(128)))
    op.add_column("effect_outbox", sa.Column("run_id", sa.String(128)))

    op.create_index(
        "workflow_instance_run", "workflow_instance", ["run_id", "created_at"]
    )
    op.create_index(
        "instance_history_run", "instance_history", ["run_id", "occurred_at"]
    )
    op.create_index("failed_attempt_run", "failed_attempt", ["run_id", "occurred_at"])
    op.create_index(
        "effect_outbox_run",
        "effect_outbox",
        ["run_id"],
        postgresql_where=sa.text("run_id IS NOT NULL"),
        sqlite_where=sa.text("run_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("effect_outbox_run", table_name="effect_outbox")
    op.drop_index("failed_attempt_run", table_name="failed_attempt")
    op.drop_index("instance_history_run", table_name="instance_history")
    op.drop_index("workflow_instance_run", table_name="workflow_instance")

    op.drop_column("effect_outbox", "run_id")
    op.drop_column("failed_attempt", "run_id")
    op.drop_column("instance_history", "run_id")
    op.drop_column("workflow_instance", "run_id")
