"""Category B -- the review pipeline (SPEC 7).

One fixed pipeline, not a configurable state machine:

    draft -> validated -> submitted -> in_review -> changes_requested
                                                 -> accepted | rejected

rl-studio let each world define arbitrary FlowConfig state machines, which made
every downstream query conditional on a per-world graph. The states are an enum,
the legal transitions are `ge_core.models.review.ALLOWED_TRANSITIONS`, and a
reviewer's mental model does not change between two tasks.

The transition table lives in `ge_core` rather than being restated here on
purpose. Enforcing it in the service layer against that single source means
adding a state is one edit; a database trigger encoding the same graph would be
a second copy that has to be migrated in lockstep with the Python.

`validated` is machine-earned, not human-granted: it means the SPEC 3.4 validity
gate passed. Nothing reaches a human reviewer until the machine has agreed it is
a real task.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.models.review import ReviewDecision, ReviewState, SubmissionTarget


class Submission(Base):
    """A contributor offering one task version for review.

    Submissions reference a task *version*, never a task: a resubmission after
    changes is a new digest and therefore a new row in `tasks` and a new row
    here. That is what makes review history immutable without SCD-2 tables --
    the unique constraint on `task_id` is what enforces it.
    """

    __tablename__ = "submissions"
    __table_args__ = (
        # One submission per task version. A second one would mean two review
        # histories for the same immutable bytes.
        sa.UniqueConstraint("task_id"),
        sa.UniqueConstraint("draft_revision_id"),
        sa.CheckConstraint(
            "num_nonnulls(task_id, draft_revision_id) = 1", name="exactly_one_subject"
        ),
        sa.CheckConstraint(
            "(target = 'rfq' AND rfq_id IS NOT NULL) OR "
            "(target IN ('review_only', 'catalog') AND rfq_id IS NULL)",
            name="target_matches_rfq",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_history_id", "task_id"],
            ["gate_history.history_id", "gate_history.task_id"],
            name="fk_submissions_evidence_history_task",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_history_id", "draft_revision_id"],
            ["gate_history.history_id", "gate_history.draft_revision_id"],
            name="fk_submissions_evidence_history_draft_revision",
            ondelete="RESTRICT",
        ),
        sa.Index("ix_submissions_state_submitted_at", "state", "submitted_at"),
    )

    submission_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="CASCADE"), nullable=True
    )
    draft_revision_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("draft_revisions.revision_id", ondelete="RESTRICT"),
        nullable=True,
    )
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    rfq_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("rfqs.rfq_id", ondelete="RESTRICT"), index=True
    )
    target: Mapped[SubmissionTarget] = mapped_column(
        pg_enum(SubmissionTarget, "submission_target"),
        nullable=False,
        default=SubmissionTarget.REVIEW_ONLY,
    )
    #: Immutable gate evidence this submission stood on. Nullable only for
    #: rows created before ticket 103; application-created rows always set it.
    evidence_history_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    state: Mapped[ReviewState] = mapped_column(
        pg_enum(ReviewState, "review_state"),
        nullable=False,
        default=ReviewState.SUBMITTED,
    )
    #: Nullable, and must hold CAN_REVIEW when set. The capability check is in
    #: the service layer because it depends on `user_capabilities`, which a
    #: foreign key cannot express.
    assigned_reviewer_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    #: First submission from a prospective contributor, routed to the SPEC 8.3
    #: qualifying queue rather than the general one.
    is_qualifying: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    supersedes_submission_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("submissions.submission_id", ondelete="SET NULL")
    )
    submitted_at: Mapped[datetime] = created_at()
    decided_at: Mapped[datetime | None] = mapped_column(Timestamp)


class Review(Base):
    """One reviewer's verdict on a submission.

    A row per verdict rather than a mutable "current decision" column on the
    submission: a submission that goes round twice has two reviews, and losing
    the first one loses the reason the contributor was asked to change anything.
    """

    __tablename__ = "reviews"

    review_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    submission_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("submissions.submission_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reviewer_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    decision: Mapped[ReviewDecision] = mapped_column(
        pg_enum(ReviewDecision, "review_decision"), nullable=False
    )
    summary: Mapped[str | None] = mapped_column(sa.Text)
    #: Feeds reviewer throughput reporting (SPEC 6.4). Nullable because a
    #: reviewer who forgets to start a timer should still be able to submit.
    time_spent_seconds: Mapped[int | None] = mapped_column(sa.Integer)
    created_at: Mapped[datetime] = created_at()


class ReviewComment(Base):
    """Structured feedback, anchored where the problem is.

    Free-text-only review is what makes resubmission cycles long. `anchor` is a
    path inside the bundle (`tests/reward.toml`) or a criterion id, so the
    workbench can render the comment next to the thing it is about instead of
    in a list at the bottom.
    """

    __tablename__ = "review_comments"

    comment_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    review_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("reviews.review_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Preserves the order the reviewer wrote them in. Without it the workbench
    #: renders comments in whatever order the planner returns.
    position: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    anchor: Mapped[str | None] = mapped_column(sa.Text)
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
