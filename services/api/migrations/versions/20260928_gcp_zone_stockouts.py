"""Add gcp_zone_stockouts: the latest failed reservation insert per zone and machine
type, shared by every job so placement ranks a stocked-out region behind others."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "183b1c2d3e4f"
down_revision: str | None = "471a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "gcp_zone_stockouts",
        sa.Column("zone", sa.Text(), nullable=False),
        sa.Column("machine_type", sa.Text(), nullable=False),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reason_code", sa.Text(), nullable=False),
        sa.Column("observed_by_job_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["observed_by_job_id"], ["job_submissions.job_id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("zone", "machine_type"),
    )


def downgrade() -> None:
    op.drop_table("gcp_zone_stockouts")
