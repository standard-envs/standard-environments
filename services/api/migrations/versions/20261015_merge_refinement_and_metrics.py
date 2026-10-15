"""Join refinement and metric projection histories."""

revision = "e947d6a3f218"
down_revision = ("d912f46ac830", "d6a3f2189b07")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema changes."""


def downgrade() -> None:
    """Return to the refinement and metric projection heads."""
