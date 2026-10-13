"""Join analysis comparison and deployment migrations without changing their history."""

revision = "f0c827d31a96"
down_revision = ("d94a63e21b08", "c4e8a1f6d203")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join both additive analysis migrations without additional schema changes."""


def downgrade() -> None:
    """Return to the two existing analysis migration heads."""
