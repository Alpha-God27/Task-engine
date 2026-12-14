"""TIM-02: a state may arm several timers at once (one per timer transition).

Revision ID: 0007
Revises: 0006
Create Date: 2026-01-07

TIM-02 says a state with two timer transitions of different durations arms BOTH
("remind after 2 days, auto-reject after 7"). The schema disagreed: the partial
unique index was

    state_timer_one_pending  UNIQUE (instance_id, state_entry) WHERE pending

which is one pending timer per VISIT, so the second transition's `arm` replaced
the first and only the last one survived.

The fix widens the key to include the arming transition, identified by its `udf`
(every transition requires one, and it is what the timer runs). Arming is still
idempotent: re-arming the same transition for the same visit supersedes the
earlier row rather than duplicating it. Arming a different transition for the
same visit now coexists, which is what TIM-02 asked for.

`COALESCE(udf, '')` is used in the index expression so a NULL udf (only possible
on a hand-written row) is still a single distinct value rather than making the
unique constraint vacuous.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("state_timer_one_pending", table_name="state_timer")
    op.create_index(
        "state_timer_one_pending_per_transition",
        "state_timer",
        ["instance_id", "state_entry", sa.text("COALESCE(udf, '')")],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("state_timer_one_pending_per_transition", table_name="state_timer")
    # Restoring the narrower key requires that no state entry currently holds
    # more than one pending timer; collapse any extras first so the old index can
    # be created at all.
    op.execute(
        """
        UPDATE state_timer SET status = 'cancelled',
               last_error = 'collapsed when the index was narrowed in 0007 downgrade'
        WHERE status = 'pending' AND id NOT IN (
            SELECT MIN(id) FROM state_timer WHERE status = 'pending'
            GROUP BY instance_id, state_entry
        )
        """
    )
    op.create_index(
        "state_timer_one_pending",
        "state_timer",
        ["instance_id", "state_entry"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )
