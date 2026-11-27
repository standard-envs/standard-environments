"""One benchmark has one running Harbor-checks sweep."""

import sqlalchemy as sa
from alembic import op

revision = "b4e2c8a91d07"
down_revision = "c1d8a4e7b2f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Refuse a second running sweep for the same benchmark."""
    op.create_index(
        "ix_harbor_check_sweeps_one_running",
        "harbor_check_sweeps",
        ["source_kind", "source_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    """Drop the one-running-sweep index."""
    op.drop_index(
        "ix_harbor_check_sweeps_one_running", table_name="harbor_check_sweeps"
    )
