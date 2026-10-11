"""Published analyses of finished runs: a round, a run group, or a set of jobs."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.analysis_targets import AnalysisTarget
from ge_api.db.base import Base, created_at, digest_check

_TARGET_KINDS = ", ".join(repr(kind.value) for kind in AnalysisTarget)


class Analysis(Base):
    """One report a plugin wrote about a target, stored as a layer manifest in CAS;
    a target keeps every analysis, and a round analysis records the revision it read."""

    __tablename__ = "analyses"
    __table_args__ = (
        sa.CheckConstraint(
            f"target_kind IN ({_TARGET_KINDS})",
            name="target_kind_known",
        ),
        sa.CheckConstraint(
            "(target_kind = 'round') = (round_id IS NOT NULL)", name="round_target"
        ),
        sa.CheckConstraint(
            "(target_kind = 'run_group') = (group_id IS NOT NULL)",
            name="run_group_target",
        ),
        sa.CheckConstraint(
            "(round_id IS NULL) = (round_revision IS NULL)",
            name="round_revision_with_round",
        ),
        sa.CheckConstraint("round_revision > 0", name="round_revision_positive"),
        sa.CheckConstraint("file_count > 0", name="file_count_positive"),
        sa.CheckConstraint("unpacked_bytes >= 0", name="unpacked_bytes_nonnegative"),
        sa.CheckConstraint(
            "char_length(producer) BETWEEN 1 AND 200", name="producer_length"
        ),
        sa.CheckConstraint(
            "model IS NULL OR char_length(model) BETWEEN 1 AND 200",
            name="model_length",
        ),
        # Not `digest_check`: that marks a CAS root, and this digest names no object.
        sa.CheckConstraint(
            "membership_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="membership_digest_shape",
        ),
        digest_check("manifest_digest"),
        sa.Index("ix_analyses_round_created", "round_id", "created_at"),
        sa.Index("ix_analyses_group_created", "group_id", "created_at"),
    )

    analysis_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    target_kind: Mapped[AnalysisTarget] = mapped_column(sa.Text, nullable=False)
    round_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("completed_rounds.round_id", ondelete="CASCADE")
    )
    round_revision: Mapped[int | None] = mapped_column(sa.Integer)
    #: The round's membership digest when the analysis read its current revision;
    #: NULL for an earlier revision, whose digest the round no longer holds.
    membership_digest: Mapped[str | None] = mapped_column(sa.Text)
    group_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("run_groups.group_id", ondelete="CASCADE")
    )
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    file_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    unpacked_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    producer: Mapped[str] = mapped_column(sa.Text, nullable=False)
    model: Mapped[str | None] = mapped_column(sa.Text)
    submitted_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = created_at()


class AnalysisJob(Base):
    """One job a `jobs` analysis read; the set is the target."""

    __tablename__ = "analysis_jobs"
    __table_args__ = (sa.Index("ix_analysis_jobs_job", "job_id"),)

    analysis_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("analyses.analysis_id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Review (Codex, PR 814), shown invalid: job rows are never deleted; run deletion
    # (`delete_owned_runs`) keeps a tombstone and sets `purged_at`, so this never fires.
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
