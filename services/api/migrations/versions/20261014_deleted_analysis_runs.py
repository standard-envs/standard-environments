"""Keep deleted plugin-run attribution and execution handles for shutdown recovery."""

import sqlalchemy as sa
from alembic import op

revision = "a928d71c46b2"
down_revision = "e91c4f782a60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Retain audit fields and allow one late execution handle."""
    op.create_table(
        "deleted_analysis_runs",
        sa.Column("analysis_id", sa.Uuid(), primary_key=True),
        sa.Column("deleted_by", sa.Text(), nullable=False),
        sa.Column("submitted_by", sa.Text()),
        sa.Column("credential_id", sa.Uuid()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text()),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("cached_input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("deployment", sa.Text()),
        sa.Column("execution", sa.Text()),
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.execute("""
        CREATE FUNCTION protect_deleted_analysis_run() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'deleted analysis audit is immutable';
            END IF;
            IF (to_jsonb(NEW) - 'execution')
                IS DISTINCT FROM (to_jsonb(OLD) - 'execution')
               OR OLD.execution IS NOT NULL OR NEW.execution IS NULL THEN
                RAISE EXCEPTION 'deleted analysis audit is immutable';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER deleted_analysis_run_immutable BEFORE UPDATE OR DELETE
        ON deleted_analysis_runs FOR EACH ROW
        EXECUTE FUNCTION protect_deleted_analysis_run();
    """)


def downgrade() -> None:
    """Remove retained deletion records and their mutation guard."""
    op.drop_table("deleted_analysis_runs")
    op.execute("DROP FUNCTION protect_deleted_analysis_run()")
