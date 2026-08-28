"""Immutable provenance for historical Harbor CLI job projections.

The projected rows deliberately use the ordinary ``job_submissions``, ``jobs``,
``trials``, and ``trial_analyses`` surfaces.  This table records the additional
fact that those normal records came from retained CLI artifacts, without making
CLI execution a second kind of run in product reads or benchmark aggregates.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check

CLI_TASK_RUN = "task_run"
CLI_TRIAL_ANALYSIS = "trial_analysis"


class CliJobImport(Base):
    """One source Harbor trial projected into one durable platform job.

    ``source_trial_id`` is globally unique so replay is idempotent even when a
    caller changes dataset scope or selects the same source directory twice.
    Task-run projections pin both the bytes that actually executed and the
    exact canonical task/publication to which the historical result is
    attributed. Analyzer projections pin that same canonical target so their
    durable job is grouped under the task it analyzed. Their output still
    belongs to ``TrialAnalysis`` and their job kind keeps them out of benchmark
    run counts.
    """

    __tablename__ = "cli_job_imports"
    __table_args__ = (
        sa.CheckConstraint(
            "projection_kind IN ('task_run','trial_analysis')",
            name="projection_kind_closed",
        ),
        sa.CheckConstraint(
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
            "AND dataset_id IS NOT NULL)",
            name="projection_shape",
        ),
        sa.CheckConstraint(
            "length(btrim(artifact_ref)) > 0 AND length(btrim(importer_version)) > 0",
            name="text_nonempty",
        ),
        digest_check("source_job_digest"),
        digest_check("source_trial_digest"),
        digest_check("source_report_digest"),
        digest_check("executed_task_digest"),
        digest_check("canonical_task_digest"),
        sa.ForeignKeyConstraint(
            ("canonical_task_id", "canonical_task_digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_cli_job_imports_canonical_task_exact",
            ondelete="RESTRICT",
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    projection_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_harbor_job_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    source_trial_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, unique=True)
    source_job_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_trial_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_report_digest: Mapped[str | None] = mapped_column(sa.Text)

    executed_task_digest: Mapped[str | None] = mapped_column(sa.Text)
    canonical_task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    canonical_task_digest: Mapped[str | None] = mapped_column(sa.Text)
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
    )

    artifact_ref: Mapped[str] = mapped_column(sa.Text, nullable=False)
    importer_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()
