"""A run-group target's frozen harness version, and the id linking sibling groups.
Revision ID: 464a1b2c3d4e. Revises: 63a252230ed3."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "464a1b2c3d4e"
down_revision: str | None = "63a252230ed3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "run_group_targets", sa.Column("harness_version", sa.Text(), nullable=True)
    )
    name = op.f("ck_run_group_targets_harness_version_bounded")
    op.create_check_constraint(
        name,
        "run_group_targets",
        "harness_version IS NULL OR length(harness_version) BETWEEN 1 AND 64",
        postgresql_not_valid=True,
    )
    op.add_column("run_groups", sa.Column("comparison_id", sa.Uuid(), nullable=True))
    op.create_index("ix_run_groups_comparison_id", "run_groups", ["comparison_id"])
    # The NOT VALID add's exclusive lock ends at this commit; the scan then blocks no writes.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE run_group_targets VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    op.drop_index("ix_run_groups_comparison_id", table_name="run_groups")
    op.drop_column("run_groups", "comparison_id")
    op.drop_constraint(
        op.f("ck_run_group_targets_harness_version_bounded"),
        "run_group_targets",
        type_="check",
    )
    op.drop_column("run_group_targets", "harness_version")
