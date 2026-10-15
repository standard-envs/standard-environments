"""Join analysis deletion and current main without additional schema changes."""

revision = "f928d610b154"
down_revision = ("e928d610a153", "f6b8a02d913c")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing migration histories."""


def downgrade() -> None:
    """Return to the analysis deletion and main heads."""
