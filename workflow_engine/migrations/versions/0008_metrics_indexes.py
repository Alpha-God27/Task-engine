"""OPS-02: the indexes the metrics API reads.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-14

`Engine.metrics()` groups instances by workflow and state, separates finished
instances from live ones for time-in-state, and groups timers and failed attempts
by workflow. These indexes make those queries a range/index scan instead of a
table scan on a large deployment.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "workflow_instance_metrics",
        "workflow_instance",
        ["completed", "workflow", "state"],
    )
    op.create_index(
        "failed_attempt_workflow",
        "failed_attempt",
        ["workflow", "udf"],
    )
    op.create_index(
        "state_timer_workflow_status",
        "state_timer",
        ["workflow", "status", "due_at"],
    )


def downgrade() -> None:
    op.drop_index("state_timer_workflow_status", table_name="state_timer")
    op.drop_index("failed_attempt_workflow", table_name="failed_attempt")
    op.drop_index("workflow_instance_metrics", table_name="workflow_instance")
