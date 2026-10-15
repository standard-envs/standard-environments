"""Join refinement and benchmark membership snapshot histories."""

revision = "e947f6b8a02d"
down_revision = ("e947d6a3f218", "f6b8a02d913c")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve both existing schema histories."""


def downgrade() -> None:
    """Restore the independent refinement and benchmark snapshot heads."""
