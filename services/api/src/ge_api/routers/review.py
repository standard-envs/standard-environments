"""The review pipeline over HTTP (SPEC 7 `review` service).

    draft -> validated -> submitted -> in_review -> changes_requested
                                                 -> accepted | rejected

Every state change goes through `services.review`, which checks
`ge_core.models.review.ALLOWED_TRANSITIONS`. An illegal transition is a **409
Conflict**, not a 400: the request is well-formed and the caller is authorized,
the resource is simply not in a state where it applies. The response says which
transitions *are* legal from where the submission actually is, because a
contributor reads that message.

Reviewing is gated on the `can_review` capability rather than a role (SPEC 6.2).
It is earned by contributors through the benchmark's talent filter, so making it
a role would resurrect the subrole system it exists to delete.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Response, status

from ge_api.authoring_schemas import (
    AuthenticationErrorRead,
    AuthoringErrorRead,
    AuthoringFileRead,
    AuthoringRevisionRead,
    AuthoringTreeEntryRead,
    AuthoringTreeRead,
)
from ge_api.db.tables import DraftRevision, Review, ReviewComment, Submission, Task
from ge_api.deps import ApiConfig, CurrentUser, DbSession, Reviewer, Storage
from ge_api.schemas import (
    DecisionCreate,
    Page,
    ReviewCommentRead,
    ReviewRead,
    SubmissionCreate,
    SubmissionDetail,
    SubmissionRead,
)
from ge_api.services.authoring import (
    AuthoringNotFound,
    list_draft_revision_tree,
    read_draft_revision_file,
)
from ge_api.services.review import (
    AuthoredRunRequired,
    IllegalTransition,
    PrivateWorkNotReviewed,
    ReviewForbidden,
    RevisionAlreadyMinted,
    claim,
    decide,
    open_submission,
)
from ge_api.services.submission_eligibility import (
    SubmissionEligibilityError,
    read_credential_provenance,
)
from ge_api.services.task_reads import task_read
from ge_core.models.review import ReviewState, SubmissionTargetError
from ge_core.ports.identity import Capability
from ge_core.ports.meter import SpendRefused

router = APIRouter(prefix="/review", tags=["review"])

_PINNED_ASSET_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {
        "model": AuthenticationErrorRead,
        "description": "Authentication required",
        "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
    },
    404: {"model": AuthoringErrorRead, "description": "Resource not visible"},
    422: {"model": AuthoringErrorRead, "description": "Invalid authoring input"},
    503: {
        "model": AuthoringErrorRead,
        "description": "Layered authoring storage unavailable",
    },
}


def _conflict(exc: IllegalTransition) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "message": str(exc),
            "from": exc.source.value,
            "to": exc.target.value,
            "allowed": exc.allowed,
        },
    )


@router.post(
    "/submissions",
    response_model=SubmissionRead,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a task version for review",
)
async def create_submission(
    principal: CurrentUser, session: DbSession, body: SubmissionCreate
) -> SubmissionRead:
    """Enter the pipeline at `submitted`.

    Refused unless the validity gate passed: `validated` is machine-earned, and
    nothing reaches a human until a nop agent scored 0.0 and the oracle scored
    1.0 (SPEC 3.4). That is the check rl-studio had no equivalent of.
    """
    try:
        submission = await open_submission(
            session,
            principal,
            body.task_id,
            draft_id=body.draft_id,
            expected_revision_id=body.expected_revision_id,
            target=body.target,
            rfq_id=body.rfq_id,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ReviewForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except AuthoredRunRequired as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "authored_run_required", "message": str(exc)},
        ) from exc
    except SubmissionTargetError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except (RevisionAlreadyMinted, PrivateWorkNotReviewed) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except SubmissionEligibilityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=exc.detail()
        ) from exc
    except IllegalTransition as exc:
        # A draft is refused only by the gate; a task past draft names its state.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "task has not passed the validity gate; "
                "a nop agent must score 0.0 and the oracle 1.0 before review"
                if exc.source is ReviewState.DRAFT
                else str(exc)
            ),
        ) from exc
    return SubmissionRead.model_validate(submission)


@router.get(
    "/queue",
    response_model=Page[SubmissionRead],
    summary="The review queue",
)
async def review_queue(
    reviewer: Reviewer,
    session: DbSession,
    settings: ApiConfig,
    state: Annotated[ReviewState | None, Query()] = None,
    qualifying_only: Annotated[
        bool, Query(description="Only first-time contributors (SPEC 8.3)")
    ] = False,
    mine: Annotated[bool, Query(description="Only submissions assigned to me")] = False,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[SubmissionRead]:
    """Throughput-optimized triage.

    Oldest first, deliberately: a queue ordered newest-first grows a permanent
    tail of submissions nobody ever reaches.
    """
    limit = min(limit, settings.max_page_size)
    conditions: list[sa.ColumnElement[bool]] = []
    if state is not None:
        conditions.append(Submission.state == state)
    else:
        # Default view: work that is actually actionable.
        conditions.append(
            Submission.state.in_([ReviewState.SUBMITTED, ReviewState.IN_REVIEW])
        )
    if qualifying_only:
        conditions.append(Submission.is_qualifying.is_(True))
    if mine:
        conditions.append(Submission.assigned_reviewer_id == reviewer.user_id)

    where = sa.and_(*conditions)
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Submission).where(where)
    )
    rows = await session.scalars(
        sa.select(Submission)
        .where(where)
        .order_by(Submission.submitted_at.asc(), Submission.submission_id.asc())
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[SubmissionRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/submissions/{submission_id}",
    response_model=SubmissionDetail,
    summary="Submission detail",
)
async def get_submission(
    principal: CurrentUser, session: DbSession, submission_id: UUID
) -> SubmissionDetail:
    """One submission, with the task it is about and every review on it.

    **This route embeds a `TaskRead` and deliberately does not apply
    `visible_to`.** Reviewing is not browsing: a reviewer reaches a task
    *through* the submission, and gating the embedded task on D17 visibility
    would empty the review queue the moment tasks became private by default --
    which is every task, from this wave on. The authorization that matters here
    is the submission's, checked immediately below.

    It is enumerated by `test_every_task_read_route_applies_visibility` as a
    covered exception rather than omitted from it, so the exemption is a
    recorded decision that a future reader has to disagree with on purpose.
    """
    submission = await _get_submission(session, submission_id)
    # The contributor who wrote it, or anyone who can review. Admins pass via
    # `Principal.has`, so that rule is not restated here.
    if submission.contributor_id != principal.user_id and not principal.has(
        Capability.CAN_REVIEW
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no submission {submission_id}",
        )

    task = (
        await session.get(Task, submission.task_id)
        if submission.task_id is not None
        else await session.scalar(
            sa.select(Task).where(
                Task.source_draft_revision_id == submission.draft_revision_id
            )
        )
    )
    reviews = await session.scalars(
        sa.select(Review)
        .where(Review.submission_id == submission_id)
        .order_by(Review.created_at.asc())
    )
    detail = SubmissionDetail.model_validate(submission)
    detail.task = (
        await task_read(session, task, principal=principal)
        if task is not None
        else None
    )
    if submission.draft_revision_id is not None:
        revision = await session.get(DraftRevision, submission.draft_revision_id)
        if revision is not None:
            detail.draft_revision = AuthoringRevisionRead(
                revision_id=revision.revision_id,
                sequence=revision.sequence,
                manifest_digest=revision.manifest_digest,
                harbor_digest=revision.harbor_digest,
            )
    if task is not None:
        detail.credential_provenance = await read_credential_provenance(
            session, task, submission.evidence_history_id
        )
    detail.reviews = [await _hydrate_review(session, r) for r in reviews]
    return detail


async def _pinned_draft_revision(
    session: DbSession, principal: CurrentUser, submission_id: UUID
) -> DraftRevision:
    submission = await session.get(Submission, submission_id)
    if (
        submission is None
        or submission.draft_revision_id is None
        or (
            submission.contributor_id != principal.user_id
            and not principal.has(Capability.CAN_REVIEW)
        )
    ):
        raise AuthoringNotFound("submission not found")
    revision = await session.get(DraftRevision, submission.draft_revision_id)
    if revision is None:
        raise AuthoringNotFound("submission not found")
    return revision


@router.get(
    "/submissions/{submission_id}/tree",
    response_model=AuthoringTreeRead,
    responses=_PINNED_ASSET_ERRORS,
)
async def pinned_submission_tree(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    response: Response,
    submission_id: UUID,
    limit: Annotated[int, Query(ge=1, le=500)] = 250,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuthoringTreeRead:
    revision = await _pinned_draft_revision(session, principal, submission_id)
    entries = await list_draft_revision_tree(storage, revision)
    response.headers["Cache-Control"] = "private, no-store"
    return AuthoringTreeRead(
        entries=[
            AuthoringTreeEntryRead.model_validate(item)
            for item in entries[offset : offset + limit]
        ],
        total=len(entries),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/submissions/{submission_id}/files/{path:path}",
    response_model=AuthoringFileRead,
    responses=_PINNED_ASSET_ERRORS,
)
async def pinned_submission_file(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    response: Response,
    submission_id: UUID,
    path: str,
) -> AuthoringFileRead:
    revision = await _pinned_draft_revision(session, principal, submission_id)
    response.headers["Cache-Control"] = "private, no-store"
    return AuthoringFileRead.model_validate(
        await read_draft_revision_file(storage, revision, path)
    )


@router.post(
    "/submissions/{submission_id}/claim",
    response_model=SubmissionRead,
    summary="Take a submission into review",
)
async def claim_submission(
    reviewer: Reviewer, session: DbSession, submission_id: UUID
) -> SubmissionRead:
    """`submitted -> in_review`, with the reviewer assigned in the same step."""
    submission = await _get_submission(session, submission_id)
    try:
        await claim(session, submission, reviewer)
    except IllegalTransition as exc:
        raise _conflict(exc) from exc
    except ReviewForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    return SubmissionRead.model_validate(submission)


@router.post(
    "/submissions/{submission_id}/decision",
    response_model=ReviewRead,
    status_code=status.HTTP_201_CREATED,
    summary="Record a review decision",
    responses={
        402: {
            "description": (
                "The contributor's fork was refused by the fork creation policy"
            )
        }
    },
)
async def create_decision(
    reviewer: Reviewer,
    session: DbSession,
    storage: Storage,
    submission_id: UUID,
    body: DecisionCreate,
) -> ReviewRead:
    """`in_review -> accepted | rejected | changes_requested`."""
    submission = await _get_submission(session, submission_id)
    try:
        review = await decide(
            session,
            submission,
            reviewer,
            body.decision,
            summary=body.summary,
            comments=[(c.anchor, c.body) for c in body.comments],
            time_spent_seconds=body.time_spent_seconds,
            storage=storage,
        )
    except IllegalTransition as exc:
        raise _conflict(exc) from exc
    except ReviewForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"The contributor's fork was refused: {exc}",
        ) from exc
    return await _hydrate_review(session, review)


@router.post(
    "/submissions/{submission_id}/resubmit",
    response_model=SubmissionRead,
    summary="Return a changes-requested submission to draft",
)
async def resubmit(
    principal: CurrentUser, session: DbSession, submission_id: UUID
) -> SubmissionRead:
    """`changes_requested -> draft`.

    The submission goes back to draft rather than straight to submitted,
    because the fix is a new digest and therefore a new task version and a new
    submission. This transition closes the old thread; it does not reopen it.
    """
    submission = await _get_submission(session, submission_id)
    if submission.contributor_id != principal.user_id and not principal.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only the contributor may resubmit",
        )
    from ge_api.services.review import transition

    try:
        await transition(session, submission, ReviewState.DRAFT)
    except IllegalTransition as exc:
        raise _conflict(exc) from exc
    return SubmissionRead.model_validate(submission)


async def _get_submission(session: DbSession, submission_id: UUID) -> Submission:
    submission = await session.get(Submission, submission_id)
    if submission is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no submission {submission_id}",
        )
    return submission


async def _hydrate_review(session: DbSession, review: Review) -> ReviewRead:
    comments = await session.scalars(
        sa.select(ReviewComment)
        .where(ReviewComment.review_id == review.review_id)
        .order_by(ReviewComment.position)
    )
    read = ReviewRead.model_validate(review)
    read.comments = [ReviewCommentRead.model_validate(c) for c in comments]
    return read
