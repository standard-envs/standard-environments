"""Join refinement and analysis usage histories without schema changes."""

revision = "e947b955d610"
down_revision = ("e947b79d42e8", "b955d610a015")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both migration histories."""


def downgrade() -> None:
    """Return to the refinement and analysis usage heads."""
