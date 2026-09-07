"""Persist prepare's full-mode admission report so later stages reuse it (254-F)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "fc9ae19ee813"
down_revision: str | Sequence[str] | None = "180a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Text, not jsonb: dataset_pipeline_runs is category B (SPEC 7.1), and
    # this is a validated document stored whole, never queried into.
    op.add_column(
        "dataset_pipeline_runs",
        sa.Column("admission_report", sa.Text(), nullable=True),
    )
    op.add_column(
        "dataset_pipeline_runs",
        sa.Column("admission_report_digest", sa.Text(), nullable=True),
    )
    op.add_column(
        "dataset_pipeline_runs",
        sa.Column("admission_report_body_digest", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "admission_report_digest_format",
        "dataset_pipeline_runs",
        "admission_report_digest IS NULL OR "
        r"admission_report_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        "admission_report_body_digest_format",
        "dataset_pipeline_runs",
        "admission_report_body_digest IS NULL OR "
        r"admission_report_body_digest ~ '^sha256:[0-9a-f]{64}$'",
    )
    op.create_check_constraint(
        "admission_report_identity_complete",
        "dataset_pipeline_runs",
        "(admission_report IS NULL AND admission_report_digest IS NULL "
        "AND admission_report_body_digest IS NULL) OR "
        "(admission_report IS NOT NULL AND admission_report_digest IS NOT NULL "
        "AND admission_report_body_digest IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_admission_report_identity_complete"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_admission_report_body_digest_format"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_dataset_pipeline_runs_admission_report_digest_format"),
        "dataset_pipeline_runs",
        type_="check",
    )
    op.drop_column("dataset_pipeline_runs", "admission_report_body_digest")
    op.drop_column("dataset_pipeline_runs", "admission_report_digest")
    op.drop_column("dataset_pipeline_runs", "admission_report")
