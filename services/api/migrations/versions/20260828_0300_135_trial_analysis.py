"""135: durable analysis of completed Harbor trials.

Revision ID: 135b1c2d3e4f
Revises: 151a1b2c3d4e
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "135b1c2d3e4f"
down_revision: str | Sequence[str] | None = "151a1b2c3d4e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trial_analyses",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("source_trial_id", sa.Uuid(), nullable=False),
        sa.Column("analysis_trial_id", sa.Uuid(), nullable=True),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("wrapper_digest", sa.Text(), nullable=True),
        sa.Column("report", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("result_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["job_submissions.job_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_trial_id"], ["trials.trial_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["analysis_trial_id"], ["trials.trial_id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index("ix_trial_analyses_source_trial_id", "trial_analyses", ["source_trial_id"])


def downgrade() -> None:
    op.drop_index("ix_trial_analyses_source_trial_id", table_name="trial_analyses")
    op.drop_table("trial_analyses")
