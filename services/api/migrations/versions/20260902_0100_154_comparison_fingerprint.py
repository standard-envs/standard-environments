"""Persist the frozen run-group comparison fingerprint."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "154g1a2b3c4d"
down_revision: str | Sequence[str] | None = "152b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("run_groups", sa.Column("comparison_fingerprint_version", sa.Text()))
    op.add_column("run_groups", sa.Column("comparison_fingerprint_digest", sa.Text()))
    op.create_check_constraint(
        op.f("ck_run_groups_comparison_fingerprint_complete"),
        "run_groups",
        "(comparison_fingerprint_version IS NULL) = "
        "(comparison_fingerprint_digest IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_run_groups_comparison_fingerprint_digest_format"),
        "run_groups",
        "comparison_fingerprint_digest IS NULL OR "
        "comparison_fingerprint_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    op.create_index(
        "ix_run_groups_comparison_fingerprint",
        "run_groups",
        ["comparison_fingerprint_version", "comparison_fingerprint_digest"],
    )


def downgrade() -> None:
    op.drop_index("ix_run_groups_comparison_fingerprint", table_name="run_groups")
    op.drop_constraint(
        op.f("ck_run_groups_comparison_fingerprint_digest_format"),
        "run_groups",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_run_groups_comparison_fingerprint_complete"),
        "run_groups",
        type_="check",
    )
    op.drop_column("run_groups", "comparison_fingerprint_digest")
    op.drop_column("run_groups", "comparison_fingerprint_version")
