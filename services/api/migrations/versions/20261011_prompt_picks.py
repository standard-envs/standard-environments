"""Let a prompt workspace name its own prompts in place of the repository's ge.toml."""

import sqlalchemy as sa
from alembic import op

revision = "5e1b7c9d2a08"
down_revision = "c7a2e9d41b6f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the picked skill folders and files; null keeps the manifest's `[prompts]`."""
    op.add_column(
        "prompt_workspaces",
        sa.Column("picked_skills", sa.ARRAY(sa.Text()), nullable=True),
    )
    op.add_column(
        "prompt_workspaces",
        sa.Column("picked_files", sa.ARRAY(sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Drop the picks; every workspace reads its manifest again."""
    op.drop_column("prompt_workspaces", "picked_files")
    op.drop_column("prompt_workspaces", "picked_skills")
