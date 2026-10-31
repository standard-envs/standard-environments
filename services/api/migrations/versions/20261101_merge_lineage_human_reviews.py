"""Join fork lineage and repository human-review schema histories."""

revision = "a6d31f8e9c42"
down_revision = ("e7b4c9a1026d", "b3e8f17a4d26")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join both applied schema histories without changing their data."""
    pass


def downgrade() -> None:
    """Remove only the join marker, retaining both migration histories."""
    pass
