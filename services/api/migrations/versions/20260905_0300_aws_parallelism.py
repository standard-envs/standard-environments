"""Persist intentional AWS concurrency limits without an implicit queue cap."""

import sqlalchemy as sa
from alembic import op

revision = "a5b4c3d2e103"
down_revision = "a5b4c3d2e102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("run_groups", sa.Column("parallelism", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "parallelism_positive", "run_groups", "parallelism IS NULL OR parallelism >= 1"
    )


def downgrade() -> None:
    op.drop_constraint("parallelism_positive", "run_groups", type_="check")
    op.drop_column("run_groups", "parallelism")
