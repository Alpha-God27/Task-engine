"""TIM-07: an unambiguous state-entry token.

Revision ID: 0006
Revises: 0005
Create Date: 2026-01-06

The staleness guard used `state_entered_at.isoformat()` as the token identifying
one visit to a state. Two visits that begin within the SAME microsecond produce
the same token, and then a timer armed by the first visit looks current to the
second. That is easy to hit with a fast self loop, and it is GUARANTEED under an
injected clock, which is exactly what the test suite uses.

`entry_seq` is a per-instance counter, incremented on every entry into a state
(including a self loop) and on creation. The token becomes `{entry_seq}@{instant}`,
so two visits differ even when the clock has not moved.

Existing rows get 0. A row's token then reads `0@{its original timestamp}`, which
is still distinct from any later visit (whose sequence is >= 1) and still matches
timers armed before this migration only if those timers' `state_entry` was written
as the bare timestamp. To avoid mis-classifying those as stale, this migration
ALSO rewrites existing timers' `state_entry` from the bare timestamp to the
`0@timestamp` form for the instance's current entry. Timers that already belonged
to an older entry are left alone (their instance's current entry no longer
matches them, which is what "stale" means).

The column is nullable-with-default 0 and NOT NULL, so the ALTER is safe on a
populated table.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workflow_instance",
        sa.Column("entry_seq", sa.Integer, nullable=False, server_default="0"),
    )

    # Keep already-armed timers of the CURRENT entry from looking stale: rewrite
    # their token to the new `0@timestamp` form. Timers of an older entry keep
    # their old token and correctly read as stale.
    op.execute(
        """
        UPDATE state_timer
        SET state_entry = '0@' || state_timer.state_entry
        WHERE status = 'pending'
          AND EXISTS (
            SELECT 1 FROM workflow_instance w
            WHERE w.id = state_timer.instance_id
              AND w.state_entered_at = state_timer.state_entry
          )
        """
    )


def downgrade() -> None:
    # Strip the `{seq}@` prefix again so the old token shape is restored. Any
    # sequence number is handled (not just 0), and a token that somehow has no
    # '@' is left untouched rather than truncated to nothing.
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect == "postgresql":
        strip = "SUBSTRING(state_entry FROM POSITION('@' IN state_entry) + 1)"
        has_at = "POSITION('@' IN state_entry) > 0"
    else:
        # SQLite (and anything else with INSTR) behaves the same way: INSTR
        # returns 0 when absent, so +1 would be 1 and SUBSTR returns the whole
        # string — but we still guard with the WHERE clause for clarity.
        strip = "SUBSTR(state_entry, INSTR(state_entry, '@') + 1)"
        has_at = "INSTR(state_entry, '@') > 0"
    op.execute(
        f"UPDATE state_timer SET state_entry = {strip} WHERE {has_at}"
    )
    op.drop_column("workflow_instance", "entry_seq")
