"""A trial's own CLI version report and its check against the pinned release.
Revision ID: 465a1b2c3d4e. Revises: 464a1b2c3d4e."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "465a1b2c3d4e"
down_revision: str | None = "464a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trials", sa.Column("reported_agent_version", sa.Text()))
    op.create_check_constraint(
        "reported_agent_version_bounded",
        "trials",
        "reported_agent_version IS NULL "
        "OR length(reported_agent_version) BETWEEN 1 AND 64",
    )
    op.add_column("trials", sa.Column("agent_version_check", sa.Text()))
    op.create_check_constraint(
        "agent_version_check",
        "trials",
        "agent_version_check IS NULL "
        "OR agent_version_check IN ('match', 'mismatch', 'unverified')",
    )


def downgrade() -> None:
    op.drop_constraint("agent_version_check", "trials", type_="check")
    op.drop_column("trials", "agent_version_check")
    op.drop_constraint("reported_agent_version_bounded", "trials", type_="check")
    op.drop_column("trials", "reported_agent_version")
