"""Review pipeline -- SPEC 7.1 category B.

One fixed pipeline, not a configurable state machine:

    draft -> validated -> submitted -> in_review -> changes_requested
                                                 -> accepted | rejected

rl-studio let each world define arbitrary FlowConfig state machines, which made
every downstream query conditional on a per-world graph. SPEC 7 drops that
outright: the states are an enum, transitions are a table in code, and we
revisit only if a real customer forces it. A reviewer's mental model should not
change between two tasks.

`validated` is machine-earned, not human-granted -- it means the SPEC 3.4
validity gate passed (nop scores 0.0, oracle scores 1.0). Nothing reaches a
human reviewer until the machine has agreed it is a real task.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class ReviewState(StrEnum):
    DRAFT = "draft"
    VALIDATED = "validated"
    SUBMITTED = "submitted"
    IN_REVIEW = "in_review"
    CHANGES_REQUESTED = "changes_requested"
    ACCEPTED = "accepted"
    REJECTED = "rejected"

    @property
    def is_terminal(self) -> bool:
        return self in (ReviewState.ACCEPTED, ReviewState.REJECTED)


class AuthoredRunStatus(StrEnum):
    """Whether the author exercised one exact revision before review."""

    NOT_APPLICABLE = "not_applicable"
    NOT_RUN = "not_run"
    RUNNING = "running"
    FAILED = "failed"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


#: A submission in these states seals its revision from editing, gating and deletion.
SEALED_STATES = frozenset(
    {
        ReviewState.SUBMITTED,
        ReviewState.IN_REVIEW,
        ReviewState.CHANGES_REQUESTED,
        ReviewState.ACCEPTED,
    }
)

#: Legal transitions. Kept as data next to the enum so a state machine change is
#: one edit, and so an invalid transition is a caught error rather than a row
#: that quietly ends up somewhere impossible.
ALLOWED_TRANSITIONS: dict[ReviewState, frozenset[ReviewState]] = {
    ReviewState.DRAFT: frozenset({ReviewState.VALIDATED}),
    ReviewState.VALIDATED: frozenset({ReviewState.DRAFT, ReviewState.SUBMITTED}),
    ReviewState.SUBMITTED: frozenset({ReviewState.IN_REVIEW}),
    ReviewState.IN_REVIEW: frozenset(
        {
            ReviewState.CHANGES_REQUESTED,
            ReviewState.ACCEPTED,
            ReviewState.REJECTED,
        }
    ),
    ReviewState.CHANGES_REQUESTED: frozenset({ReviewState.DRAFT}),
    ReviewState.ACCEPTED: frozenset(),
    ReviewState.REJECTED: frozenset(),
}


def can_transition(source: ReviewState, target: ReviewState) -> bool:
    return target in ALLOWED_TRANSITIONS[source]


class ReviewDecision(StrEnum):
    APPROVE = "approve"
    REQUEST_CHANGES = "request_changes"
    REJECT = "reject"


class SubmissionTarget(StrEnum):
    """Why this task version is entering review."""

    REVIEW_ONLY = "review_only"
    RFQ = "rfq"
    CATALOG = "catalog"


class SubmissionTargetError(ValueError):
    """A declared target disagrees with the submission's RFQ relation."""


def validate_submission_target(target: SubmissionTarget, rfq_id: UUID | None) -> None:
    """Require RFQ intent and an RFQ relation to be declared together."""
    if target is SubmissionTarget.RFQ and rfq_id is None:
        raise SubmissionTargetError("submission target 'rfq' requires rfq_id")
    if target is not SubmissionTarget.RFQ and rfq_id is not None:
        raise SubmissionTargetError(
            f"submission target {target.value!r} does not accept rfq_id; "
            "declare target 'rfq'"
        )


class Submission(BaseModel):
    """A contributor offering one task version for review.

    Submissions reference a task *version*, never a task: a resubmission after
    changes is a new digest and therefore a new submission (SPEC 2). That is
    what makes review history immutable without SCD-2 tables.
    """

    submission_id: UUID
    task_id: UUID  # -> TaskRecord.task_id (a specific version)
    contributor_id: str  # -> User.user_id
    target: SubmissionTarget = SubmissionTarget.REVIEW_ONLY
    rfq_id: UUID | None = None  # set when submitted against an RFQ (SPEC 8.2)
    evidence_history_id: UUID | None = None
    state: ReviewState = ReviewState.SUBMITTED
    assigned_reviewer_id: str | None = None  # -> User.user_id, needs CAN_REVIEW
    is_qualifying: bool = False  # first submission, routed to the SPEC 8.3 gate
    supersedes_submission_id: UUID | None = None
    submitted_at: datetime | None = None
    decided_at: datetime | None = None

    @model_validator(mode="after")
    def _target_matches_rfq(self) -> Submission:
        validate_submission_target(self.target, self.rfq_id)
        return self


class ReviewComment(BaseModel):
    """Structured feedback, anchored where the problem is.

    Free-text-only review is what makes resubmission cycles long. `anchor` is a
    path inside the bundle (`tests/reward.toml`) or a criterion id, so the
    workbench can put the comment next to the thing it is about.
    """

    anchor: str | None = None
    body: str


class Review(BaseModel):
    """One reviewer's verdict on a submission."""

    review_id: UUID
    submission_id: UUID
    reviewer_id: str  # -> User.user_id
    decision: ReviewDecision
    summary: str | None = None
    comments: list[ReviewComment] = Field(default_factory=list)
    time_spent_seconds: int | None = None  # feeds reviewer throughput, SPEC 6.4
    created_at: datetime | None = None
