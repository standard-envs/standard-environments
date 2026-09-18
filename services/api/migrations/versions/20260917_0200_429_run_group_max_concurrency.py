"""User-set max concurrency for a run riding a subscription CLI (429)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "429b2c3d4e5f"
down_revision: str | Sequence[str] | None = "427a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("run_groups", sa.Column("max_concurrency", sa.Integer()))
    op.create_check_constraint(
        op.f("ck_run_groups_max_concurrency_positive"),
        "run_groups",
        "max_concurrency IS NULL OR max_concurrency >= 1",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_run_groups_max_concurrency_positive"),
        "run_groups",
        type_="check",
    )
    op.drop_column("run_groups", "max_concurrency")
