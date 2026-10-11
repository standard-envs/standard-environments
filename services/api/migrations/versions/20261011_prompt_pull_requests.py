"""Remember the pull request a prompt workspace opened, so later pushes update it."""

import sqlalchemy as sa
from alembic import op

revision = "a3c8e1f0b7d2"
down_revision = "5e1b7c9d2a08"
branch_labels = None
depends_on = None

COLUMNS = {
    "pr_number": sa.Integer(),
    "pr_url": sa.Text(),
    "pr_branch": sa.Text(),
    "pr_base_commit": sa.Text(),
    "pr_paths": sa.ARRAY(sa.Text()),
}


def upgrade() -> None:
    """Add the pull request's number, link, branch and the commit it branched from."""
    for name, kind in COLUMNS.items():
        op.add_column("prompt_workspaces", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    """Drop the pull request columns; the pull itself stays on GitHub."""
    for name in reversed(COLUMNS):
        op.drop_column("prompt_workspaces", name)
