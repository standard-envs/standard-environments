"""154 B2: retain launch-time total tasks for run-group detail."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "154d1b2c3d4e"
down_revision: str | Sequence[str] | None = "160a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "run_groups", sa.Column("total_task_count", sa.Integer(), nullable=True)
    )
    op.create_check_constraint(
        "total_covers_selected",
        "run_groups",
        "total_task_count IS NULL OR total_task_count >= selected_task_count",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_run_groups_total_covers_selected"), "run_groups", type_="check"
    )
    op.drop_column("run_groups", "total_task_count")
