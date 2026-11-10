"""Join the catalog search and observed configuration effort histories."""

revision = "c71e4a9d2b58"
down_revision = ("f3a9c1e47b20", "b6d3f91c8e47")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema changes."""


def downgrade() -> None:
    """Return to the catalog search and observed effort heads."""
