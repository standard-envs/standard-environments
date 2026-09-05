"""Add wave-pacing metadata to the run-group placement decision (ticket 180)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "180a1b2c3d4e"
down_revision: str | Sequence[str] | None = "164a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "run_group_placement_decisions",
        sa.Column("quota_paced", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("run_group_placement_decisions", "quota_paced")
