"""Join refinement and harness quota histories."""

revision = "e947b79d42e8"
down_revision = ("e947f6b8a02d", "b79d42e8a016")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema histories."""


def downgrade() -> None:
    """Restore independent refinement and harness quota heads."""
