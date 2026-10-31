"""Join repository human reviews with benchmark builder schema history."""

revision = "f6a2d984c71b"
down_revision = ("a93e6b1f2c07", "c4e8b2169a03")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join both applied schema histories without changing their data."""
    pass


def downgrade() -> None:
    """Remove only the join marker, leaving both branch histories intact."""
    pass
