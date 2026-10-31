"""Join repository import scanning and human-review schema histories."""

revision = "f2c9a81d760e"
down_revision = ("a6d31f8e9c42", "e41c7d2a9b03")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Retain both existing schema histories without changing their data."""
    pass


def downgrade() -> None:
    """Remove only the join marker, retaining both migration histories."""
    pass
