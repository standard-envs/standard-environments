"""A benchmark Harbor-checks press stores one sweep and chains its tasks."""

import sqlalchemy as sa
from alembic import op

revision = "c1d8a4e7b2f6"
down_revision = "413eb7d9c2f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the sweep row a benchmark press advances one task at a time."""
    op.create_table(
        "harbor_check_sweeps",
        sa.Column(
            "sweep_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("pressed_by", sa.Text(), nullable=False),
        sa.Column("submitted_by", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("picked_model", sa.Text(), nullable=True),
        sa.Column(
            "agent_options",
            sa.dialects.postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("environment", sa.Text(), nullable=False),
        sa.Column("estimated_usd", sa.Float(), nullable=False),
        sa.Column("publish_images", sa.Boolean(), nullable=False),
        sa.Column("task_ids", sa.dialects.postgresql.ARRAY(sa.Uuid()), nullable=False),
        sa.Column(
            "job_ids",
            sa.dialects.postgresql.ARRAY(sa.Uuid()),
            nullable=False,
            server_default=sa.text("'{}'::uuid[]"),
        ),
        sa.Column(
            "next_index", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("current_job_id", sa.Uuid(), nullable=True),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'running'")
        ),
        sa.Column("stop_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "source_kind IN ('dataset', 'custom')", name="harbor_sweep_source_known"
        ),
        sa.CheckConstraint(
            "status IN ('running', 'done', 'stopped', 'cancelled')",
            name="harbor_sweep_status_known",
        ),
        sa.CheckConstraint("next_index >= 0", name="harbor_sweep_index_nonnegative"),
    )
    op.create_index(
        "ix_harbor_check_sweeps_source",
        "harbor_check_sweeps",
        ["source_kind", "source_id"],
    )
    op.create_index(
        "ix_harbor_check_sweeps_current_job",
        "harbor_check_sweeps",
        ["current_job_id"],
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    """Remove the benchmark Harbor-checks sweep."""
    op.drop_index(
        "ix_harbor_check_sweeps_current_job", table_name="harbor_check_sweeps"
    )
    op.drop_index("ix_harbor_check_sweeps_source", table_name="harbor_check_sweeps")
    op.drop_table("harbor_check_sweeps")
