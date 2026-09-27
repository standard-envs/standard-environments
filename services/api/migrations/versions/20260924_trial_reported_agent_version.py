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


_CHECKS = (
    (
        "ck_trials_reported_agent_version_bounded",
        "reported_agent_version IS NULL "
        "OR length(reported_agent_version) BETWEEN 1 AND 64",
    ),
    (
        "ck_trials_agent_version_check",
        "agent_version_check IS NULL "
        "OR agent_version_check IN ('match', 'mismatch', 'unverified')",
    ),
)


def upgrade() -> None:
    op.add_column("trials", sa.Column("reported_agent_version", sa.Text()))
    op.add_column("trials", sa.Column("agent_version_check", sa.Text()))
    for name, condition in _CHECKS:
        op.create_check_constraint(
            op.f(name), "trials", condition, postgresql_not_valid=True
        )
    # The NOT VALID adds' exclusive lock ends at this commit; the scans then block no writes.
    with op.get_context().autocommit_block():
        for name, _condition in _CHECKS:
            op.execute(f"ALTER TABLE trials VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    for name, _condition in reversed(_CHECKS):
        op.drop_constraint(op.f(name), "trials", type_="check")
    op.drop_column("trials", "agent_version_check")
    op.drop_column("trials", "reported_agent_version")
