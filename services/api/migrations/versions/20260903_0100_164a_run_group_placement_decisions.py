"""Add the shared run-group placement decision (ticket 164 KTD3)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "164a1b2c3d4e"
down_revision: str | Sequence[str] | None = "232a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "run_group_placement_decisions",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("candidate_index", sa.Integer(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("zone", sa.Text(), nullable=True),
        sa.Column("machine_type", sa.Text(), nullable=True),
        sa.Column("decided_by_job_id", sa.Uuid(), nullable=True),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "candidate_index >= 0",
            name=op.f("ck_run_group_placement_decisions_candidate_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["decided_by_job_id"], ["job_submissions.job_id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("group_id"),
    )


def downgrade() -> None:
    op.drop_table("run_group_placement_decisions")
