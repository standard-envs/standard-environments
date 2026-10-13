"""Join analysis and draft-deletion histories without additional schema changes."""

revision = "a62d8e90f713"
down_revision = ("f0c827d31a96", "d7e1a9c3b502")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing migration histories."""


def downgrade() -> None:
    """Return to the existing analysis and draft-deletion heads."""
