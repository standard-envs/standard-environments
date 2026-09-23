"""456: normalized evaluated configuration for comparable benchmark trials.

Revision ID: 211a1b2c3d4e
Revises: 460a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "211a1b2c3d4e"
down_revision: str | None = "460a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_submissions", sa.Column("source_agent_job_id", sa.Uuid()))
    op.create_foreign_key(
        op.f("fk_job_submissions_source_agent_job_id_job_submissions"),
        "job_submissions",
        "job_submissions",
        ["source_agent_job_id"],
        ["job_id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        op.f("ix_job_submissions_source_agent_job_id"),
        "job_submissions",
        ["source_agent_job_id"],
    )
    op.add_column(
        "trials",
        sa.Column("evaluation_config", postgresql.JSONB(astext_type=sa.Text())),
    )
    op.add_column("trials", sa.Column("evaluation_config_digest", sa.Text()))
    op.create_check_constraint(
        op.f("ck_trials_evaluation_config_complete"),
        "trials",
        "(evaluation_config IS NULL) = (evaluation_config_digest IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_trials_evaluation_config_digest"),
        "trials",
        "evaluation_config_digest IS NULL OR "
        "evaluation_config_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    op.create_index(
        "ix_trials_evaluation_config_task",
        "trials",
        ["evaluation_config_digest", "task_id", "finished_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_trials_evaluation_config_task",
        table_name="trials",
    )
    op.drop_constraint(
        op.f("ck_trials_evaluation_config_digest"), "trials", type_="check"
    )
    op.drop_constraint(
        op.f("ck_trials_evaluation_config_complete"), "trials", type_="check"
    )
    op.drop_column("trials", "evaluation_config_digest")
    op.drop_column("trials", "evaluation_config")
    op.drop_index(
        op.f("ix_job_submissions_source_agent_job_id"),
        table_name="job_submissions",
    )
    op.drop_constraint(
        op.f("fk_job_submissions_source_agent_job_id_job_submissions"),
        "job_submissions",
        type_="foreignkey",
    )
    op.drop_column("job_submissions", "source_agent_job_id")
