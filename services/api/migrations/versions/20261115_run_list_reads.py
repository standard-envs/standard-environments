"""Record which shape the stored run rows were last built for, and tell the pages that
read them when a row is written. Revision ID: 8c3e5a17d924."""

import sqlalchemy as sa
from alembic import op

revision = "8c3e5a17d924"
down_revision = "577af28f5169"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """The one-row marker the consumer writes and the REST reads check, and the trigger
    that sends a written row's page subjects (`live_change_run_group_summaries`' twin)."""
    op.create_table(
        "run_list_state",
        sa.Column("id", sa.Boolean(), primary_key=True, server_default=sa.true()),
        sa.Column("shape", sa.Text(), nullable=False),
        sa.Column(
            "built_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id", name="one_row"),
    )
    # A page re-reads on the run's own commit, before the pass writes its row, so the
    # row's write brings the page the stored values; a deleted submitter has no page.
    op.execute("""
        CREATE FUNCTION live_change_run_list_rows() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE written run_list_rows;
        BEGIN
            IF TG_OP = 'DELETE' THEN written := OLD; ELSE written := NEW; END IF;
            PERFORM pg_notify('ge_live_changes', 'job_stage:' || written.job_id);
            IF written.submitted_by IS NOT NULL THEN
                PERFORM pg_notify(
                    'ge_live_changes', 'user_runs:' || written.submitted_by
                );
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER live_change_write
        AFTER INSERT OR UPDATE OF digest OR DELETE ON run_list_rows
        FOR EACH ROW EXECUTE FUNCTION live_change_run_list_rows()
    """)


def downgrade() -> None:
    """Drop the trigger, its function and the marker; REST then reads live again."""
    op.execute("DROP TRIGGER live_change_write ON run_list_rows")
    op.execute("DROP FUNCTION live_change_run_list_rows()")
    op.drop_table("run_list_state")
