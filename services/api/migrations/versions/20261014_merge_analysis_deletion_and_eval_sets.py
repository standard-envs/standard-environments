"""Join analysis deletion and evaluation sets without additional schema changes."""

revision = "c928e5a714d0"
down_revision = ("a928d71c46b2", "5e7a1c2d9b40")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing migration histories."""


def downgrade() -> None:
    """Return to the analysis deletion and evaluation set heads."""
