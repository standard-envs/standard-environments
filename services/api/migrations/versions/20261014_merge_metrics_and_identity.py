"""Join metric projection and identity recovery histories."""

revision = "c3e8b2f49016"
down_revision = ("f8b2d640a913", "b38ca917f052")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema changes."""


def downgrade() -> None:
    """Return to the existing metric and identity heads."""
