"""What analysts concluded, as rows: the attempts a report read, its misses and the
durable issues its suggestions raised. Traces and reports stay in the content store."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.analysis_targets import IssueState
from ge_api.db.base import Base

_STATES = ", ".join(repr(state.value) for state in IssueState)


class AnalysisAttempt(Base):
    """One attempt a report read, from its results file; what later reads count from."""

    __tablename__ = "analysis_attempts"
    __table_args__ = (sa.Index("ix_analysis_attempts_trial_id", "trial_id"),)

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The attempt's line in the results file, so a retried projection writes it once.
    position: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: NULL when the report names no trial held here; deleting a trial deletes this row.
    trial_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trials.trial_id", ondelete="CASCADE")
    )
    job_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    task_name: Mapped[str | None] = mapped_column(sa.Text)
    capability_key: Mapped[str | None] = mapped_column(sa.Text)
    harness: Mapped[str | None] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    outcome: Mapped[str | None] = mapped_column(sa.Text)
    reward: Mapped[float | None] = mapped_column(sa.Float)
    error_type: Mapped[str | None] = mapped_column(sa.Text)
    #: The analyst's invented-claim assessment (ADR-0034 H1); NULL when explicitly null
    #: or absent, which `invented_claim_schema` tells apart (NULL: the line had none).
    invented_claim: Mapped[bool | None] = mapped_column(sa.Boolean)
    invented_claim_schema: Mapped[int | None] = mapped_column(sa.SmallInteger)
    #: A positive finding's `[{path, locator}]`; its claim stays in the report files.
    invented_claim_evidence: Mapped[list[dict[str, str]] | None] = mapped_column(
        JSONB(none_as_null=True)
    )


class AnalysisMiss(Base):
    """One thing an analyst recorded an agent missing, with its cause and habit."""

    __tablename__ = "analysis_misses"

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    task_name: Mapped[str | None] = mapped_column(sa.Text)
    configuration: Mapped[str | None] = mapped_column(sa.Text)
    cause: Mapped[str] = mapped_column(sa.Text, nullable=False)
    habit: Mapped[str | None] = mapped_column(sa.Text)


class ImprovementIssue(Base):
    """A suggestion kept across analyses of one benchmark or dataset; a reader of the
    analysis that raised it reads it, and that analysis's delete takes it."""

    __tablename__ = "improvement_issues"
    __table_args__ = (
        sa.CheckConstraint(
            "(custom_benchmark_id IS NULL) <> (dataset_id IS NULL)", name="one_scope"
        ),
        sa.CheckConstraint(f"state IN ({_STATES})", name="state_known"),
        sa.UniqueConstraint("origin_analysis_id", "suggestion_id"),
        sa.Index("ix_improvement_issues_custom_benchmark_id", "custom_benchmark_id"),
        sa.Index("ix_improvement_issues_dataset_id", "dataset_id"),
    )

    issue_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    custom_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE")
    )
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
    )
    origin_analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        nullable=False,
    )
    #: The suggestion's id in that report, and the suggestion as it stands there, which
    #: the next analysis is handed unchanged.
    suggestion_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    suggestion: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: The task names the suggestion applies to; empty means the whole run.
    tasks: Mapped[list[str]] = mapped_column(sa.ARRAY(sa.Text), nullable=False)
    state: Mapped[IssueState] = mapped_column(sa.Text, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    #: The last analysis that found it still there.
    last_seen_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    dismissed_reason: Mapped[str | None] = mapped_column(sa.Text)
    dismissed_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    dismissed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class IssueVerdict(Base):
    """An analyst's verdict on an issue from one analysis, read only by that analysis's
    readers; a suggestion naming no configuration gets one per configuration."""

    __tablename__ = "issue_verdicts"
    __table_args__ = (sa.Index("ix_issue_verdicts_analysis_id", "analysis_id"),)

    issue_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("improvement_issues.issue_id", ondelete="CASCADE"),
        primary_key=True,
    )
    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    verdict: Mapped[str] = mapped_column(sa.Text, nullable=False)
    evidence: Mapped[str] = mapped_column(sa.Text, nullable=False)
    configuration: Mapped[str | None] = mapped_column(sa.Text)
