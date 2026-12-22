"""What a comparison of run groups came from, and what it measured."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.analysis_targets import MeasuredVerdict
from ge_api.db.base import Base, created_at

_VERDICTS = ", ".join(repr(verdict.value) for verdict in MeasuredVerdict)


class ComparisonOrigin(Base):
    """The report, and the issue when one is named, a comparison set out to test; it
    goes with the comparison's first group."""

    __tablename__ = "comparison_origins"
    __table_args__ = (
        sa.Index("ix_comparison_origins_issue_id", "issue_id"),
        sa.Index("ix_comparison_origins_baseline_group_id", "baseline_group_id"),
    )

    comparison_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    baseline_group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        nullable=False,
    )
    analysis_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("analyses.analysis_id", ondelete="SET NULL")
    )
    issue_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("improvement_issues.issue_id", ondelete="SET NULL")
    )


class ComparisonVerdict(Base):
    """One sibling against its comparison's first group on one measure, overwritten
    when a regrade or retry moves the scores."""

    __tablename__ = "comparison_verdicts"
    __table_args__ = (
        sa.CheckConstraint(f"verdict IN ({_VERDICTS})", name="verdict_known"),
    )

    comparison_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        primary_key=True,
    )
    measure: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    baseline_group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
        nullable=False,
    )
    verdict: Mapped[MeasuredVerdict] = mapped_column(sa.Text, nullable=False)
    #: The tasks both arms scored on; every number below is over these.
    tasks: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    delta: Mapped[float | None] = mapped_column(sa.Float)
    ci_low: Mapped[float | None] = mapped_column(sa.Float)
    ci_high: Mapped[float | None] = mapped_column(sa.Float)
    #: The smallest gap these tasks could detect. This and the interval are for one
    #: test; `comparison_verdict_reads._read` restates both for the siblings.
    mde: Mapped[float | None] = mapped_column(sa.Float)
    wins: Mapped[int | None] = mapped_column(sa.Integer)
    losses: Mapped[int | None] = mapped_column(sa.Integer)
    #: Holm-adjusted across the comparison's siblings on this measure.
    p_holm: Mapped[float | None] = mapped_column(sa.Float)
    computed_at: Mapped[datetime] = created_at()


class ComparisonAsk(Base):
    """A comparison measure that failed or found no event after its score committed.
    Producers insert; the worker deletes a done ask or narrows it to its failures."""

    __tablename__ = "comparison_asks"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    #: Jobs whose comparisons are looked up again, when the first lookup failed.
    job_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    #: Comparisons to measure as named.
    comparison_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
