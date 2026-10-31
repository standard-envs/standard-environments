"""Join campaign and repository human-review schema histories."""

revision = "d8f4a1c92e63"
down_revision = ("f6a2d984c71b", "c7a3e9d15f28")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join both applied schema histories without changing their data."""
    pass


def downgrade() -> None:
    """Remove only the join marker, leaving both branch histories intact."""
    pass
