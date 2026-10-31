"""Join benchmark-builder and repository human-review schema histories."""

revision = "e7b4c9a1026d"
down_revision = ("d8f4a1c92e63", "6d2f0b8e41c3")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join both applied schema histories without changing their data."""
    pass


def downgrade() -> None:
    """Remove only the join marker, leaving both branch histories intact."""
    pass
