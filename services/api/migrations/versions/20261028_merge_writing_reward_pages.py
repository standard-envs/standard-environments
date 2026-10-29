"""Join writing review with the stored-page and reward-map schema branches."""

revision = "d82f6a19c405"
down_revision = ("c49a72e8bd10", "7c1d4e9a52b3")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Retain both already-applied branches without rewriting their history."""
    pass


def downgrade() -> None:
    """Leave branch-specific downgrade operations with their own revisions."""
    pass
