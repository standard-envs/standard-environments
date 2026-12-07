"""Set the compute markup to 1.25 from 2026-12-08."""

from alembic import op

revision = "4b7e92d1c6a3"
down_revision = "c7d4e9a1f208"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Append the 1.25 markup; a row already starting that day fails the insert."""
    op.execute(
        "INSERT INTO compute_markups (multiplier, effective_from) "
        "VALUES (1.25, DATE '2026-12-08')"
    )


def downgrade() -> None:
    """Keep the row: compute_markups is append-only and refuses DELETE."""
