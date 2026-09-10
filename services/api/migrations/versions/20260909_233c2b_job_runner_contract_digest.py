"""233c-2b: the wanted contract digest a queued job admits against.

Revision ID: 7f4a1c9e2b6d
Revises: 83da9f2883d8
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7f4a1c9e2b6d"
down_revision: str | None = "83da9f2883d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column("runner_contract_digest", sa.Text(), nullable=True),
    )
    # The worker's claim() admission gate: one succeeded row per digest.
    op.create_index(
        "ix_runner_image_builds_digest_succeeded",
        "runner_image_builds",
        ["contract_digest"],
        postgresql_where=sa.text("status = 'succeeded'::run_status"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_runner_image_builds_digest_succeeded", table_name="runner_image_builds"
    )
    op.drop_column("job_submissions", "runner_contract_digest")
