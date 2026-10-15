"""Join metric projection and evaluation-set histories."""

revision = "d6a3f2189b07"
down_revision = ("c3e8b2f49016", "5e7a1c2d9b40")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema changes."""


def downgrade() -> None:
    """Return to the existing metrics and evaluation-set heads."""
