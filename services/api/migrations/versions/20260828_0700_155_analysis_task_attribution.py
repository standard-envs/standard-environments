"""155: attach imported analyzer jobs to their canonical task.
Revision ID: 155a1b2c3d4e; revises: 154a1b2c3d4e.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "155a1b2c3d4e"
down_revision: str | Sequence[str] | None = "154a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_SHAPE = (
    "(projection_kind = 'task_run' "
    "AND source_report_digest IS NULL "
    "AND executed_task_digest IS NOT NULL "
    "AND canonical_task_id IS NOT NULL "
    "AND canonical_task_digest IS NOT NULL "
    "AND dataset_id IS NOT NULL) "
    "OR (projection_kind = 'trial_analysis' "
    "AND source_report_digest IS NOT NULL "
    "AND executed_task_digest IS NULL "
    "AND canonical_task_id IS NOT NULL "
    "AND canonical_task_digest IS NOT NULL "
    "AND dataset_id IS NOT NULL)"
)

_OLD_SHAPE = (
    "(projection_kind = 'task_run' "
    "AND source_report_digest IS NULL "
    "AND executed_task_digest IS NOT NULL "
    "AND canonical_task_id IS NOT NULL "
    "AND canonical_task_digest IS NOT NULL "
    "AND dataset_id IS NOT NULL) "
    "OR (projection_kind = 'trial_analysis' "
    "AND source_report_digest IS NOT NULL "
    "AND executed_task_digest IS NULL "
    "AND canonical_task_id IS NULL "
    "AND canonical_task_digest IS NULL "
    "AND dataset_id IS NULL)"
)


def upgrade() -> None:
    op.drop_constraint(
        op.f("ck_cli_job_imports_projection_shape"),
        "cli_job_imports",
        type_="check",
    )
    op.execute(
        "UPDATE cli_job_imports AS analysis_import "
        "SET canonical_task_id = run_import.canonical_task_id, "
        "canonical_task_digest = run_import.canonical_task_digest, "
        "dataset_id = run_import.dataset_id "
        "FROM trial_analyses AS analysis "
        "JOIN cli_job_imports AS run_import "
        "ON run_import.source_trial_id = analysis.source_trial_id "
        "AND run_import.projection_kind = 'task_run' "
        "WHERE analysis_import.job_id = analysis.job_id "
        "AND analysis_import.projection_kind = 'trial_analysis'"
    )
    op.execute(
        "UPDATE job_submissions AS job "
        "SET task_id = provenance.canonical_task_id "
        "FROM cli_job_imports AS provenance "
        "WHERE provenance.job_id = job.job_id "
        "AND provenance.projection_kind = 'trial_analysis'"
    )
    op.create_check_constraint(
        op.f("ck_cli_job_imports_projection_shape"),
        "cli_job_imports",
        _NEW_SHAPE,
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_cli_job_imports_projection_shape"),
        "cli_job_imports",
        type_="check",
    )
    op.execute(
        "UPDATE job_submissions AS job SET task_id = NULL "
        "FROM cli_job_imports AS provenance "
        "WHERE provenance.job_id = job.job_id "
        "AND provenance.projection_kind = 'trial_analysis'"
    )
    op.execute(
        "UPDATE cli_job_imports SET canonical_task_id = NULL, "
        "canonical_task_digest = NULL, dataset_id = NULL "
        "WHERE projection_kind = 'trial_analysis'"
    )
    op.create_check_constraint(
        op.f("ck_cli_job_imports_projection_shape"),
        "cli_job_imports",
        _OLD_SHAPE,
    )
