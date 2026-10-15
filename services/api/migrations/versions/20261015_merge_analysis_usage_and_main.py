"""Join analysis usage and current main without additional schema changes."""

revision = "b955d610a015"
down_revision = ("a928f610c015", "b79d42e8a016")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing migration histories."""


def downgrade() -> None:
    """Return to the analysis usage and main heads."""
