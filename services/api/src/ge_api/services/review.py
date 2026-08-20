"""The review pipeline (SPEC 7).

    draft -> validated -> submitted -> in_review -> changes_requested
                                                 -> accepted | rejected

**Every transition goes through `transition()`.** There is no other way to
change a submission's state, which is what makes the state machine real rather
than aspirational. rl-studio let each world define its own FlowConfig graph, so
every downstream query became conditional on a per-world state machine; here the
graph is `ge_core.models.review.ALLOWED_TRANSITIONS` and a reviewer's mental
model does not change between two tasks.

**The table is not restated here.** It lives in `ge_core` and is imported.
Encoding the same graph a second time -- in a database trigger, in a validator,
in the frontend -- means every future state change is a lockstep migration
across copies, and the copies drift in the meantime.

**Task and submission move together.** `tasks.state` and
`submissions.state` are the same `ReviewState` enum describing one lifecycle
(SPEC 7.1). Letting them diverge would mean the catalog and the review queue
disagreeing about whether a task is accepted, so `transition()` writes both.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Contributor,
    Review,
    ReviewComment,
    Submission,
    Task,
    ValidityGateResult,
)
from ge_api.services.submission_eligibility import (
    SubmissionEligibilityCode,
    SubmissionEligibilityError,
    evaluate_submission_eligibility,
)
from ge_core.models.review import (
    ALLOWED_TRANSITIONS,
    ReviewDecision,
    ReviewState,
    SubmissionTarget,
    can_transition,
    validate_submission_target,
)
from ge_core.ports.identity import Capability, Principal

#: What each decision means for the pipeline. A mapping rather than a chain of
#: ifs so that adding a decision is a row here and a member in `ge_core`, and
#: so the two stay visibly parallel.
DECISION_TARGET: dict[ReviewDecision, ReviewState] = {
    ReviewDecision.APPROVE: ReviewState.ACCEPTED,
    ReviewDecision.REQUEST_CHANGES: ReviewState.CHANGES_REQUESTED,
    ReviewDecision.REJECT: ReviewState.REJECTED,
}


class IllegalTransition(ValueError):
    """A transition the pipeline does not permit.

    Carries both states and the legal set, because the caller turns this into a
    409 that a contributor reads. "Invalid state" with no alternatives is a
    support ticket.
    """

    def __init__(self, source: ReviewState, target: ReviewState) -> None:
        self.source = source
        self.target = target
        self.allowed = sorted(s.value for s in ALLOWED_TRANSITIONS[source])
        super().__init__(
            f"cannot move a submission from {source.value!r} to {target.value!r}; "
            f"legal transitions from {source.value!r} are {self.allowed or ['(none)']}"
        )


class ReviewForbidden(PermissionError):
    """The caller may not act on this submission."""


async def transition(
    session: AsyncSession,
    submission: Submission,
    target: ReviewState,
) -> Submission:
    """Move a submission, or refuse.

    The refusal is the feature. A state machine that only rejects illegal
    transitions in the UI is a state machine that gets bypassed by the first
    script anyone writes against the API.
    """
    if not can_transition(submission.state, target):
        raise IllegalTransition(submission.state, target)

    submission.state = target
    if target.is_terminal:
        submission.decided_at = datetime.now(UTC)

    # One lifecycle, two rows. Keeping them in step here rather than leaving it
    # to callers is why the catalog and the review queue cannot disagree.
    await session.execute(
        sa.update(Task).where(Task.task_id == submission.task_id).values(state=target)
    )
    await session.flush()
    return submission


async def open_submission(
    session: AsyncSession,
    principal: Principal,
    task_id: UUID,
    *,
    target: SubmissionTarget = SubmissionTarget.REVIEW_ONLY,
    rfq_id: UUID | None = None,
) -> Submission:
    """Submit a task version for review.

    Two gates before a human is involved.

    The task must be the caller's, unless they are an admin -- submitting
    someone else's work is not a thing the pipeline should make possible.

    The validity gate must have passed. `validated` is machine-earned (SPEC
    3.4): nothing reaches a reviewer until a do-nothing agent has scored 0.0 and
    the oracle has scored 1.0. This is the check that rl-studio had no
    equivalent of, and it is the reason reviewers are not the ones discovering
    that a task measures nothing.
    """
    validate_submission_target(target, rfq_id)

    # Shared mutex with gate finalization: a submission pins either the whole
    # current verdict and its exact history, or the next one, never a mixture.
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id).with_for_update()
    )
    if task is None:
        raise LookupError(f"no task {task_id}")
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise ReviewForbidden("a task may only be submitted by its contributor")

    gate = await session.get(ValidityGateResult, task_id)
    if gate is None or not gate.passed:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED)

    try:
        eligibility = await evaluate_submission_eligibility(session, task_id, target)
    except SubmissionEligibilityError as exc:
        if exc.code in {
            SubmissionEligibilityCode.GATE_MISSING,
            SubmissionEligibilityCode.GATE_NOT_PASSING,
        }:
            raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED) from exc
        raise

    existing = await session.scalar(
        sa.select(Submission).where(Submission.task_id == task_id)
    )
    if existing is not None:
        raise ReviewForbidden(
            f"task version {task_id} already has submission {existing.submission_id}"
        )

    # A contributor still in `qualifying` gets routed to the SPEC 8.3 gate
    # queue. Computed at submission time rather than read live, so a
    # contributor promoted mid-review does not silently move queues.
    contributor = await session.get(Contributor, principal.user_id)
    is_qualifying = contributor is not None and contributor.status.value == "qualifying"

    # A resubmission supersedes the submission for the previous version of the
    # same task, which is what preserves the thread across digests.
    supersedes = await session.scalar(
        sa.select(Submission.submission_id)
        .join(Task, Task.task_id == Submission.task_id)
        .where(
            Task.org == task.org,
            Task.name == task.name,
            Task.version == task.version - 1,
        )
    )

    submission = Submission(
        task_id=task_id,
        contributor_id=task.contributor_id,
        target=target,
        rfq_id=rfq_id,
        evidence_history_id=eligibility.evidence_history_id,
        state=ReviewState.SUBMITTED,
        is_qualifying=is_qualifying,
        supersedes_submission_id=supersedes,
    )
    session.add(submission)
    await session.flush()

    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(state=ReviewState.SUBMITTED)
    )
    return submission


async def claim(
    session: AsyncSession, submission: Submission, principal: Principal
) -> Submission:
    """Take a submission into review.

    Assignment and transition happen together: a submission in `in_review` with
    no reviewer is a row nobody is accountable for, and it is how a queue grows
    a permanent tail.
    """
    if not principal.has(Capability.CAN_REVIEW):
        raise ReviewForbidden("reviewing requires the can_review capability")
    if (
        submission.assigned_reviewer_id
        and submission.assigned_reviewer_id != principal.user_id
        and not principal.is_admin
    ):
        raise ReviewForbidden(f"already assigned to {submission.assigned_reviewer_id}")
    submission.assigned_reviewer_id = principal.user_id
    return await transition(session, submission, ReviewState.IN_REVIEW)


async def decide(
    session: AsyncSession,
    submission: Submission,
    principal: Principal,
    decision: ReviewDecision,
    *,
    summary: str | None = None,
    comments: list[tuple[str | None, str]] | None = None,
    time_spent_seconds: int | None = None,
) -> Review:
    """Record a verdict and move the submission.

    A contributor may not review their own work. That is a rule about the
    calibration signal as much as about fairness: judge-vs-GT agreement is
    worthless if the GT came from the person being measured.
    """
    if not principal.has(Capability.CAN_REVIEW):
        raise ReviewForbidden("reviewing requires the can_review capability")
    if submission.contributor_id == principal.user_id:
        raise ReviewForbidden("a contributor may not review their own submission")

    review = Review(
        submission_id=submission.submission_id,
        reviewer_id=principal.user_id,
        decision=decision,
        summary=summary,
        time_spent_seconds=time_spent_seconds,
    )
    session.add(review)
    await session.flush()

    for position, (anchor, body) in enumerate(comments or []):
        session.add(
            ReviewComment(
                review_id=review.review_id,
                position=position,
                anchor=anchor,
                body=body,
            )
        )

    await transition(session, submission, DECISION_TARGET[decision])
    await _update_contributor_counts(session, submission, decision)
    await session.flush()
    return review


async def _update_contributor_counts(
    session: AsyncSession, submission: Submission, decision: ReviewDecision
) -> None:
    """Keep reputation inputs current.

    Counters rather than a score, and incremented here rather than derived on
    read: the inputs are cheap to maintain and expensive to recompute across a
    growing review history. An acceptance also promotes a qualifying
    contributor, which is the SPEC 8.3 talent filter in one line.
    """
    contributor = await session.get(Contributor, submission.contributor_id)
    if contributor is None:
        return
    if decision is ReviewDecision.APPROVE:
        contributor.accepted_task_count += 1
        if contributor.status.value == "qualifying":
            from ge_core.models.user import ContributorStatus

            contributor.status = ContributorStatus.ACTIVE
    elif decision is ReviewDecision.REJECT:
        contributor.rejected_task_count += 1
