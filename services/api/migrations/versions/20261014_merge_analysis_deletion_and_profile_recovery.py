"""Join analysis deletion and profile recovery without additional schema changes."""

revision = "e91c4f782a60"
down_revision = ("5289f1dea6c8", "b38ca917f052")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing migration histories."""


def downgrade() -> None:
    """Return to the analysis deletion and profile recovery heads."""
