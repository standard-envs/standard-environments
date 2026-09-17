"""Persist a job's gateway transport launch retries (422, Codex security r2)."""

import sqlalchemy as sa
from alembic import op

revision = "e4f1a7c2b9d3"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column(
            "gateway_launch_retries",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "gateway_launch_retries")
