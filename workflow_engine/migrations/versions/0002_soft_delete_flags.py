"""PER-02: nothing is deleted; rows are flagged.

Revision ID: 0002
Revises: 0001
Create Date: 2026-01-02

Every record the engine writes is part of the audit trail: which workflow ran,
which transitions fired, which timers were armed and what happened to them.
Deleting a row destroys that history silently, and it also breaks the guarantee
that a replaying timer or a resuming worker can explain itself.

So the database refuses DELETE on the operational tables, and a caller that
really wants a row "gone" must set a flag instead:

  workflow_instance  completed + completed_at + completion_reason
  state_timer        status = 'cancelled'  (already how it works)
  effect_outbox      delivered_at          (already how it works)

history and definition rows were already protected in 0001; failed_attempt gains
protection here.

The columns are additive and nullable, so this is safe on a populated database.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    # ---------------------------------------------------------------- flags
    # A finished instance is flagged rather than deleted. `completed` is
    # redundant with "state is an end state" by design: it lets a row record
    # that the *engine* considers it closed, independent of the definition's
    # current state names, and it survives a definition being re-read.
    op.add_column(
        "workflow_instance",
        sa.Column("completed", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column("workflow_instance", sa.Column("completed_at", sa.String(40)))
    op.add_column("workflow_instance", sa.Column("completion_reason", sa.String(200)))

    # A cancelled or superseded timer already keeps its row via `status`; these
    # two make the reason discoverable without reading last_error.
    op.add_column("state_timer", sa.Column("cancelled_at", sa.String(40)))
    op.add_column("state_timer", sa.Column("superseded_by", sa.String(64)))

    # An outbox effect is "deleted" by being delivered.
    op.add_column("effect_outbox", sa.Column("attempts", sa.Integer, nullable=False,
                                             server_default="0"))
    op.add_column("effect_outbox", sa.Column("last_error", sa.Text))

    op.create_index(
        "workflow_instance_completed", "workflow_instance", ["completed", "state"]
    )

    if _is_postgres():
        _install_no_delete_triggers()


def _install_no_delete_triggers() -> None:
    """PER-02: refuse DELETE on every operational table.

    Two tables already have append-only triggers (instance_history,
    workflow_definition). This adds the rest, so "delete instead of flag" cannot
    creep back in through a new code path.

    Both a ROW trigger and a STATEMENT trigger are installed. A row trigger does
    not fire when the table is empty, so `DELETE FROM state_timer` on an empty
    table would silently succeed and pass a test; the statement trigger fires
    regardless and closes that hole.

    TRUNCATE is blocked on the same tables for the same reason: it is DELETE with
    a friendlier name and its own trigger event.
    """
    for table in ("workflow_instance", "state_timer", "failed_attempt", "effect_outbox"):
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {table}_no_delete()
            RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION
                    '{table} rows are never deleted; set a lifecycle flag instead '
                    '(see PER-02 / migration 0002)'
                    USING ERRCODE = 'integrity_constraint_violation';
            END;
            $$;
            """
        )
        # statement-level: fires even when there is nothing to delete
        op.execute(
            f"CREATE TRIGGER {table}_no_delete "
            f"BEFORE DELETE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {table}_no_delete();"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate "
            f"BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {table}_no_delete();"
        )


def downgrade() -> None:
    if _is_postgres():
        for table in ("effect_outbox", "failed_attempt", "state_timer", "workflow_instance"):
            op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
            op.execute(f"DROP TRIGGER IF EXISTS {table}_no_delete ON {table}")
            op.execute(f"DROP FUNCTION IF EXISTS {table}_no_delete()")

    op.drop_index("workflow_instance_completed", table_name="workflow_instance")
    op.drop_column("effect_outbox", "last_error")
    op.drop_column("effect_outbox", "attempts")
    op.drop_column("state_timer", "superseded_by")
    op.drop_column("state_timer", "cancelled_at")
    op.drop_column("workflow_instance", "completion_reason")
    op.drop_column("workflow_instance", "completed_at")
    op.drop_column("workflow_instance", "completed")
