"""Join the gateway call records and judge effort histories."""

revision = "525956acc6d6"
down_revision = ("5e2c8a71d4b9", "9b4e7f2a1c63")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema changes."""


def downgrade() -> None:
    """Return to the gateway call records and judge effort heads."""
