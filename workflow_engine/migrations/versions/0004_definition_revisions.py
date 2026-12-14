"""PER-02: record every write to a draft, so draft edits leave a trace.

Revision ID: 0004
Revises: 0003
Create Date: 2026-01-04

workflow_definition stores only the CURRENT body of a draft. Saving the same
draft twice overwrites the first body, so the audit trail could not answer
"what did this draft look like before?" — the one place in the system where a
write destroyed an earlier state.

workflow_definition_revision is an append-only side table: one row per write
(creation and every update), numbered per (name, version). Once the draft is
published the definition is immutable, so revisions stop being added; the rows
stay as the record of how the published body came to be.

Rows are never updated or deleted, matching the rest of the audit trail.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workflow_definition_revision",
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("recorded_at", sa.String(40), nullable=False),
        sa.PrimaryKeyConstraint("name", "version", "revision"),
        sa.CheckConstraint("revision >= 1", name="definition_revision_positive"),
    )
    op.create_index(
        "definition_revision_lookup",
        "workflow_definition_revision",
        ["name", "version", "revision"],
    )


def downgrade() -> None:
    op.drop_index("definition_revision_lookup", table_name="workflow_definition_revision")
    op.drop_table("workflow_definition_revision")
