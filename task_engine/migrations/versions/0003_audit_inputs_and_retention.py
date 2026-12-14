"""PER-02 / PER-07 / PER-08: record the caller's inputs, and age out ctx snapshots.

Revision ID: 0003
Revises: 0002
Create Date: 2026-01-03

Two additions to instance_history, both additive and nullable, so this is safe
on a populated database:

  inputs         the caller-supplied data that drove the action, as JSON text.
                 PER-02 asked for the audit row to explain a move; without this
                 the row said WHAT happened but not with what data.

  ctx_redacted        PER-07: True once a row's ctx snapshot has been aged out.
  ctx_redacted_at     when that happened.

PER-07 ("configurable retention for history snapshots") deliberately does NOT
delete rows. The row, its from/to/action/trigger/udf/actor and timestamp are the
audit trail and survive forever; only the (potentially large, potentially
sensitive) ctx payload ages out. Redaction is itself an UPDATE, so the append-only
trigger from 0001 has to permit exactly this one transition and nothing else:

    ctx   non-NULL  ->  '{}'      and ctx_redacted  false -> true
    every other column must be unchanged

Any other UPDATE, and every DELETE, is still refused.

PER-08 note (grants): the application role having no UPDATE/DELETE rights on
instance_history is a DEPLOYMENT concern and is not created here. This migration
does not create roles or issue GRANT/REVOKE. In production, provision the
application role separately with:

    GRANT SELECT, INSERT ON instance_history TO <app_role>;
    REVOKE UPDATE, DELETE, TRUNCATE ON instance_history FROM <app_role>;

The triggers above are the in-database guarantee that holds even if a role is
misconfigured; the grants are defence in depth on top of them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.add_column("instance_history", sa.Column("inputs", sa.Text))
    op.add_column(
        "instance_history",
        sa.Column("ctx_redacted", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column("instance_history", sa.Column("ctx_redacted_at", sa.String(40)))

    # PER-07: the query the redactor runs — find snapshots older than the window.
    op.create_index(
        "instance_history_redaction",
        "instance_history",
        ["occurred_at", "ctx_redacted"],
        postgresql_where=sa.text("ctx_redacted = false"),
        sqlite_where=sa.text("ctx_redacted = 0"),
    )

    if _is_postgres():
        _replace_append_only_trigger()


def _replace_append_only_trigger() -> None:
    """Re-create instance_history_append_only to allow ONLY redaction.

    The old trigger refused every UPDATE. PER-07 needs one narrow exception, so
    the rule becomes: an UPDATE is allowed iff it is a redaction — ctx becomes
    '{}' , ctx_redacted flips to true, ctx_redacted_at is set, and nothing else
    changed. Everything else still raises, and DELETE still always raises.
    """
    op.execute("DROP TRIGGER IF EXISTS instance_history_append_only ON instance_history")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION instance_history_append_only()
        RETURNS TRIGGER LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'instance_history is append-only; row % cannot be deleted',
                    OLD.id USING ERRCODE = 'integrity_constraint_violation';
            END IF;

            -- PER-07: the one permitted UPDATE. A redaction clears the snapshot
            -- and sets the marker; the audit columns must be untouched.
            IF OLD.ctx_redacted = false
               AND NEW.ctx_redacted = true
               AND NEW.ctx = '{}'
               AND NEW.ctx_redacted_at IS NOT NULL
               AND NEW.instance_id   IS NOT DISTINCT FROM OLD.instance_id
               AND NEW.from_state    IS NOT DISTINCT FROM OLD.from_state
               AND NEW.to_state      IS NOT DISTINCT FROM OLD.to_state
               AND NEW.trigger_name  IS NOT DISTINCT FROM OLD.trigger_name
               AND NEW.action        IS NOT DISTINCT FROM OLD.action
               AND NEW.udf           IS NOT DISTINCT FROM OLD.udf
               AND NEW.actor         IS NOT DISTINCT FROM OLD.actor
               AND NEW.idempotency_key IS NOT DISTINCT FROM OLD.idempotency_key
               AND NEW.occurred_at   IS NOT DISTINCT FROM OLD.occurred_at
               AND NEW.inputs        IS NOT DISTINCT FROM OLD.inputs
            THEN
                RETURN NEW;
            END IF;

            RAISE EXCEPTION
                'instance_history is append-only; row % can only be updated by redaction',
                OLD.id USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$;
        """
    )
    op.execute(
        "CREATE TRIGGER instance_history_append_only "
        "BEFORE UPDATE OR DELETE ON instance_history "
        "FOR EACH ROW EXECUTE FUNCTION instance_history_append_only();"
    )


def downgrade() -> None:
    if _is_postgres():
        # put the strict append-only trigger back before dropping its columns
        op.execute("DROP TRIGGER IF EXISTS instance_history_append_only ON instance_history")
        op.execute(
            """
            CREATE OR REPLACE FUNCTION instance_history_append_only()
            RETURNS TRIGGER LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'instance_history is append-only; row % cannot be updated',
                        OLD.id USING ERRCODE = 'integrity_constraint_violation';
                END IF;
                RAISE EXCEPTION 'instance_history is append-only; row % cannot be deleted',
                    OLD.id USING ERRCODE = 'integrity_constraint_violation';
            END;
            $$;
            """
        )
        op.execute(
            "CREATE TRIGGER instance_history_append_only "
            "BEFORE UPDATE OR DELETE ON instance_history "
            "FOR EACH ROW EXECUTE FUNCTION instance_history_append_only();"
        )

    op.drop_index("instance_history_redaction", table_name="instance_history")
    op.drop_column("instance_history", "ctx_redacted_at")
    op.drop_column("instance_history", "ctx_redacted")
    op.drop_column("instance_history", "inputs")
