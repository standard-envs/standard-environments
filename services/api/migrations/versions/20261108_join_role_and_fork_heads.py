"""Join the plugin-role and task-run-return heads, which share one parent."""

revision = "e5d1c07a9b34"
down_revision = ("c4a8f1d27e93", "a4c7e19b3d62")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Change nothing: both branches' tables stay as they are."""


def downgrade() -> None:
    """Change nothing: Alembic returns to the two heads."""
