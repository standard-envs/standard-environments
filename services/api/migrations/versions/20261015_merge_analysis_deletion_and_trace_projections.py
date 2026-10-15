"""Join analysis deletion and trace projections without additional schema changes."""

revision = "e928d610a153"
down_revision = ("c928e5a714d0", "d6a3f2189b07")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing migration histories."""


def downgrade() -> None:
    """Return to the analysis deletion and trace projection heads."""
