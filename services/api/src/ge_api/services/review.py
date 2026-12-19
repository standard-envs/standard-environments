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

from dataclasses import asdict
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Contributor,
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    GateHistory,
    GateHistoryRung,
    Review,
    ReviewComment,
    ScoreRefreshQueue,
    Submission,
    Task,
    TaskDraft,
    User,
    ValidityGateResult,
)
from ge_api.services.authored_runs import (
    authored_revision_run_status,
    authored_task_run_status,
)
from ge_api.services.bundles import (
    BundleError,
    BundleMetadata,
    harbor_content_digest_from_entries,
    lock_task_identity,
    parse_bundle_off_loop,
)
from ge_api.services.controlled_taxonomy import inherit_task_taxonomy
from ge_api.services.fork_admission import admit_fork
from ge_api.services.orgs import org_refusal
from ge_api.services.profile import UNNAMED
from ge_api.services.submission_eligibility import (
    SubmissionEligibilityCode,
    SubmissionEligibilityError,
    evaluate_submission_eligibility,
)
from ge_api.services.task_taxonomy import ExtractedTaxonomy, resolve_taxonomy
from ge_core.bundle import parse_view
from ge_core.models.review import (
    ALLOWED_TRANSITIONS,
    AuthoredRunStatus,
    ReviewDecision,
    ReviewState,
    SubmissionTarget,
    can_transition,
    validate_submission_target,
)
from ge_core.models.task import NOT_USER_SETTABLE, TaskProvenance, TaskVisibility
from ge_core.ports.identity import Capability, Principal
from ge_core.ports.storage import ObjectStorage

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

    def __init__(
        self, source: ReviewState, target: ReviewState, *, reason: str | None = None
    ) -> None:
        self.source = source
        self.target = target
        # Why a mint refused, in the author's words, when the cause is theirs to fix.
        self.reason = reason
        self.allowed = sorted(s.value for s in ALLOWED_TRANSITIONS[source])
        super().__init__(
            f"cannot move a submission from {source.value!r} to {target.value!r}; "
            f"legal transitions from {source.value!r} are {self.allowed or ['(none)']}"
        )


class ReviewForbidden(PermissionError):
    """The caller may not act on this submission."""


class RevisionAlreadyMinted(RuntimeError):
    """A revision the owner already saved as a version; review cannot mint it again."""


class PrivateWorkNotReviewed(RuntimeError):
    """Review-only review is the way to public; private, shared and collaborative
    work saves without it (#908), and goes public through a catalog submission."""


def refuse_private_review(visibility: TaskVisibility | None) -> None:
    """Refuse a review-only submission of work whose visibility review never sets."""
    if visibility not in NOT_USER_SETTABLE:
        raise PrivateWorkNotReviewed(
            "only a public task's version is reviewed; save private, shared or "
            "collaborative work as a version, or fork it to edit"
        )


class AuthoredRunRequired(RuntimeError):
    """The contributor has not completed an ordinary run of this exact version."""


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

    previous_state = submission.state
    submission.state = target
    if target.is_terminal:
        submission.decided_at = datetime.now(UTC)

    # One lifecycle, two rows. Keeping them in step here rather than leaving it
    # to callers is why the catalog and the review queue cannot disagree.
    if submission.task_id is not None:
        from ge_api.services.canonical_task_counts import lock_task_writes

        # Lock Task before canonical member rows to match visibility.set_visibility;
        # `can_transition` allows no move to the same state, so this always changes it.
        await session.execute(
            sa.select(Task.task_id)
            .where(Task.task_id == submission.task_id)
            .with_for_update()
        )
        await lock_task_writes(session, tasks=[submission.task_id])
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == submission.task_id)
            .values(state=target)
        )
    await session.flush()
    if submission.task_id is not None and (
        previous_state is ReviewState.ACCEPTED or target is ReviewState.ACCEPTED
    ):
        # Queue family projection so score-family locks precede publication locks.
        await session.execute(
            sa.insert(ScoreRefreshQueue).from_select(
                ("task_org", "task_name"),
                sa.select(Task.org, Task.name).where(
                    Task.task_id == submission.task_id
                ),
            )
        )
    if submission.task_id is not None and previous_state != target:
        from ge_api.services.canonical_task_counts import (
            refresh_canonical_member_readiness,
        )

        await refresh_canonical_member_readiness(session, [submission.task_id])
    return submission


async def open_submission(
    session: AsyncSession,
    principal: Principal,
    task_id: UUID | None = None,
    *,
    draft_id: UUID | None = None,
    expected_revision_id: UUID | None = None,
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
    if task_id is None:
        if draft_id is None or expected_revision_id is None:
            raise ValueError(
                "draft submissions require draft_id and expected_revision_id"
            )
        return await _open_draft_submission(
            session,
            principal,
            draft_id,
            expected_revision_id,
            target=target,
            rfq_id=rfq_id,
        )

    # Shared mutex with gate finalization: a submission pins either the whole
    # current verdict and its exact history, or the next one, never a mixture.
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id).with_for_update()
    )
    if task is None:
        raise LookupError(f"no task {task_id}")
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise ReviewForbidden("a task may only be submitted by its contributor")
    if target is SubmissionTarget.REVIEW_ONLY:
        refuse_private_review(task.visibility)

    gate = await session.get(ValidityGateResult, task_id)
    if gate is None or not gate.passed:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED)
    run_status = await authored_task_run_status(session, task)
    if run_status not in {
        AuthoredRunStatus.COMPLETED,
        AuthoredRunStatus.NOT_APPLICABLE,
    }:
        raise AuthoredRunRequired(
            "run this authored task successfully before submitting "
            f"({run_status.value})"
        )

    submission_subject = Submission.task_id == task_id
    if task.source_draft_revision_id is not None:
        submission_subject = sa.or_(
            submission_subject,
            Submission.draft_revision_id == task.source_draft_revision_id,
        )
    existing = await session.scalar(sa.select(Submission).where(submission_subject))
    if existing is not None:
        raise ReviewForbidden(
            f"task version {task_id} already has submission {existing.submission_id}"
        )
    if task.state not in (ReviewState.DRAFT, ReviewState.VALIDATED):
        raise IllegalTransition(task.state, ReviewState.SUBMITTED)

    try:
        eligibility = await evaluate_submission_eligibility(session, task_id, target)
    except SubmissionEligibilityError as exc:
        if exc.code in {
            SubmissionEligibilityCode.GATE_MISSING,
            SubmissionEligibilityCode.GATE_NOT_PASSING,
        }:
            raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED) from exc
        raise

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

    from ge_api.services.canonical_task_counts import lock_task_writes

    # As `transition` does: the task row, then the member rows its trigger writes.
    await lock_task_writes(session, tasks=[task_id])
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(state=ReviewState.SUBMITTED)
    )
    return submission


async def _draft_check_proven(
    session: AsyncSession,
    gate: DraftRevisionGateResult,
    revision: DraftRevision,
    history: GateHistory,
) -> bool:
    """Whether the revision's check pass came from a run tied to its sealed history:
    a ladder check run, or the Harbor-checks job whose nop and oracle the seal names."""
    if gate.quality_check_job_id is not None and await session.scalar(
        sa.select(DraftQualityCheckRun.job_id).where(
            DraftQualityCheckRun.job_id == gate.quality_check_job_id,
            DraftQualityCheckRun.revision_id == revision.revision_id,
            DraftQualityCheckRun.evidence_history_id == history.history_id,
        )
    ):
        return True
    return gate.harbor_checks_job_id is not None and bool(
        await session.scalar(
            sa.select(GateHistoryRung.job_id)
            .where(
                GateHistoryRung.history_id == history.history_id,
                GateHistoryRung.job_id == gate.harbor_checks_job_id,
            )
            .limit(1)
        )
    )


async def _open_draft_submission(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    expected_revision_id: UUID,
    *,
    target: SubmissionTarget,
    rfq_id: UUID | None,
) -> Submission:
    """Pin a currently passing immutable draft revision for review, never a Task."""
    if target is not SubmissionTarget.REVIEW_ONLY or rfq_id is not None:
        raise ReviewForbidden("draft submissions are review_only")
    draft = await session.scalar(
        sa.select(TaskDraft)
        .where(TaskDraft.draft_id == draft_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if draft is None:
        raise LookupError(f"no draft {draft_id}")
    if draft.contributor_id != principal.user_id and not principal.is_admin:
        raise LookupError(f"no draft {draft_id}")
    refuse_private_review(
        None
        if draft.base_task_id is None
        else await session.scalar(
            sa.select(Task.visibility).where(Task.task_id == draft.base_task_id)
        )
    )
    revision = await session.scalar(
        sa.select(DraftRevision)
        .where(DraftRevision.revision_id == draft.current_revision_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if revision is None or revision.revision_id != expected_revision_id:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED)
    if await session.scalar(
        sa.select(Task.task_id).where(
            Task.source_draft_revision_id == revision.revision_id
        )
    ):
        raise RevisionAlreadyMinted(
            "this revision is already saved as a version; edit the draft to submit it"
        )
    gate = await session.scalar(
        sa.select(DraftRevisionGateResult)
        .where(DraftRevisionGateResult.revision_id == revision.revision_id)
        .with_for_update()
    )
    if gate is None or not gate.passed or gate.evidence_history_id is None:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED)
    history = await session.scalar(
        sa.select(GateHistory).where(
            GateHistory.history_id == gate.evidence_history_id,
            GateHistory.draft_revision_id == revision.revision_id,
            GateHistory.task_id.is_(None),
            GateHistory.digest == revision.harbor_digest,
        )
    )
    if history is None:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED)
    if not await _draft_check_proven(session, gate, revision, history):
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.SUBMITTED)
    run_status = await authored_revision_run_status(
        session, revision, draft.contributor_id
    )
    if run_status is not AuthoredRunStatus.COMPLETED:
        raise AuthoredRunRequired(
            "run this authored task revision successfully before submitting "
            f"({run_status.value})"
        )
    if await session.scalar(
        sa.select(Submission.submission_id).where(
            Submission.draft_revision_id == revision.revision_id
        )
    ):
        raise ReviewForbidden(
            f"draft revision {revision.revision_id} already has a submission"
        )
    contributor = await session.get(Contributor, draft.contributor_id)
    supersedes = await session.scalar(
        sa.select(Submission.submission_id)
        .join(DraftRevision, Submission.draft_revision_id == DraftRevision.revision_id)
        .join(TaskDraft, DraftRevision.draft_id == TaskDraft.draft_id)
        .where(
            DraftRevision.draft_id == draft.draft_id,
            TaskDraft.org == draft.org,
            TaskDraft.name == draft.name,
            DraftRevision.sequence < revision.sequence,
        )
        .order_by(DraftRevision.sequence.desc())
    )
    if supersedes is None and draft.base_task_id is not None:
        supersedes = await session.scalar(
            sa.select(Submission.submission_id)
            .join(Task, Task.source_draft_revision_id == Submission.draft_revision_id)
            .where(Task.task_id == draft.base_task_id)
        )
    submission = Submission(
        draft_revision_id=revision.revision_id,
        contributor_id=draft.contributor_id,
        target=target,
        evidence_history_id=history.history_id,
        state=ReviewState.SUBMITTED,
        is_qualifying=contributor is not None
        and contributor.status.value == "qualifying",
        supersedes_submission_id=supersedes,
    )
    session.add(submission)
    await session.flush()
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
        holder = await session.scalar(
            sa.select(User.display_name).where(
                User.user_id == submission.assigned_reviewer_id
            )
        )
        raise ReviewForbidden(f"already assigned to {holder or UNNAMED}")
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
    storage: ObjectStorage | None = None,
) -> Review:
    """Record a verdict and move the submission.

    A contributor may not review their own work. That is a rule about the
    calibration signal as much as about fairness: judge-vs-GT agreement is
    worthless if the GT came from the person being measured.
    """
    locked = await session.scalar(
        sa.select(Submission)
        .where(Submission.submission_id == submission.submission_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise IllegalTransition(ReviewState.DRAFT, DECISION_TARGET[decision])
    submission = locked
    if not principal.has(Capability.CAN_REVIEW):
        raise ReviewForbidden("reviewing requires the can_review capability")
    if submission.contributor_id == principal.user_id:
        raise ReviewForbidden("a contributor may not review their own submission")
    if decision is ReviewDecision.APPROVE and submission.draft_revision_id is not None:
        if storage is None:
            raise RuntimeError("draft approval requires bundle storage")
        await _seal_draft_submission(session, submission, principal, storage)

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


async def mint_task_from_revision(
    session: AsyncSession,
    storage: ObjectStorage,
    draft: TaskDraft,
    revision: DraftRevision,
    *,
    base_task: Task | None,
    fork_parent: Task | None,
    state: ReviewState,
    refused_from: ReviewState,
    check_fork_policy: bool = True,
) -> tuple[Task, BundleMetadata]:
    """Build the immutable task a draft revision describes and supersede its base.
    Saves ask the fork policy; the seal re-admits a draft that stored no org."""
    await lock_task_identity(session, draft.org, draft.name)
    if await session.scalar(
        sa.select(Task.task_id).where(Task.digest == revision.harbor_digest)
    ):
        raise IllegalTransition(refused_from, ReviewState.ACCEPTED)
    organization_id: UUID | None = None
    if draft.base_task_id is None:
        if await session.scalar(
            sa.select(Task.task_id).where(
                Task.org == draft.org, Task.name == draft.name
            )
        ):
            # Review (#920): ingest refuses a push under an open new-task draft's name
            # (TaskIdentityInAuthoring), so this is reached by a fork draft saved once;
            # test_a_fork_draft_saves_as_a_private_fork_of_its_parent asserts it.
            raise IllegalTransition(
                ReviewState.DRAFT,
                ReviewState.ACCEPTED,
                reason=f"{draft.org}/{draft.name} already exists; edit the saved task",
            )
        refusal = await org_refusal(
            session,
            draft.contributor_id,
            draft.org,
            draft.name,
            fork=fork_parent is not None and fork_parent.org == draft.org,
        )
        if refusal is not None:
            raise IllegalTransition(refused_from, ReviewState.ACCEPTED, reason=refusal)
        if fork_parent is not None:
            if check_fork_policy or draft.organization_id is None:
                organization_id = await admit_fork(
                    session, user_id=draft.contributor_id
                )
                draft.organization_id = organization_id
            else:
                organization_id = draft.organization_id
        version = 1
    else:
        # Review note (PR 811): edit drafts keep `may_edit`, not the org guard. A
        # demoted admin's edit of their canonical task still needs a reviewer's yes.
        if (
            base_task is None
            or base_task.superseded_by_task_id is not None
            or (base_task.org, base_task.name) != (draft.org, draft.name)
            or base_task.contributor_id != draft.contributor_id
        ):
            raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
        version = base_task.version + 1
    async with parse_view(storage, revision.manifest_digest) as opened:
        digest = harbor_content_digest_from_entries(opened.root, opened.entries)
        if digest != revision.harbor_digest:
            raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
        try:
            metadata = await parse_bundle_off_loop(opened.root)
        except BundleError as exc:
            raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED) from exc
    if (metadata.org, metadata.name) != (draft.org, draft.name):
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    provenance = (
        base_task.provenance
        if base_task
        else (
            fork_parent.provenance
            if fork_parent is not None
            else TaskProvenance.CONTRIBUTED
        )
    )
    visibility = base_task.visibility if base_task else TaskVisibility.PRIVATE
    # The same resolution ingest applies: registry labels, never raw candidates.
    taxonomy = await resolve_taxonomy(
        session,
        ExtractedTaxonomy(domain=metadata.domain, category=metadata.category),
        catalog_dataset_id=None,
        source_task_id=metadata.qualified_name,
        persist=False,
    )
    lineage = (
        draft.forked_from_digest
        if draft.forked_from_digest is not None
        else base_task.forked_from_digest
        if base_task is not None
        else None
    )
    task = Task(
        org=draft.org,
        name=draft.name,
        version=version,
        digest=revision.harbor_digest,
        archive_digest=revision.manifest_digest,
        source_draft_revision_id=revision.revision_id,
        forked_from_digest=lineage,
        state=state,
        provenance=provenance,
        visibility=visibility,
        contributor_id=draft.contributor_id,
        organization_id=organization_id,
        title=metadata.title,
        summary=metadata.summary,
        domain=taxonomy.domain,
        category=taxonomy.category,
        difficulty=metadata.difficulty,
        case_key=metadata.case_key,
        review_metadata=metadata.review_metadata,
        tags=metadata.tags,
        profile_version=metadata.profile_version,
        task_format_version=metadata.task_format_version,
        has_structured_prompt=metadata.has_structured_prompt,
        has_golden_trajectory=metadata.has_golden_trajectory,
        app_slugs=metadata.app_slugs,
        runtime_verifier_environment_mode=metadata.runtime_verifier_environment_mode,
        runtime_has_explicit_steps=metadata.runtime_has_explicit_steps,
        runtime_image_references=metadata.runtime_image_references,
        runtime_image_policy=metadata.runtime_image_policy,
        runtime_index_revision=metadata.runtime_index_revision,
        **asdict(metadata.declared_limits),
    )
    session.add(task)
    await session.flush()
    source = base_task or fork_parent
    if source is not None:
        await inherit_task_taxonomy(session, source.task_id, task)
    if base_task is not None:
        # Review finding shown invalid: both callers passing base_task lock it first
        # with populate_existing=True (FOR NO KEY UPDATE in save_private_version, FOR
        # UPDATE in _seal_draft_submission), so a draft-save race test cannot fail on
        # base_task.follow_origin and is omitted under Tests rule 8.
        prior_follow_origin = await session.scalar(
            sa.update(Task)
            .where(Task.task_id == base_task.task_id)
            .values(superseded_by_task_id=task.task_id)
            .returning(Task.follow_origin)
            .execution_options(synchronize_session="fetch")
        )
        if lineage is not None and prior_follow_origin is not None:
            task.follow_origin = prior_follow_origin
            await session.flush()
    return task, metadata


async def _seal_draft_submission(
    session: AsyncSession,
    submission: Submission,
    principal: Principal,
    storage: ObjectStorage,
) -> Task:
    """Mint exactly one immutable task from the submission's pinned revision."""
    locked = await session.scalar(
        sa.select(Submission)
        .where(Submission.submission_id == submission.submission_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        locked is None
        or locked.draft_revision_id is None
        or locked.state is not ReviewState.IN_REVIEW
        or (
            locked.assigned_reviewer_id is not None
            and locked.assigned_reviewer_id != principal.user_id
            and not principal.is_admin
        )
        or locked.contributor_id == principal.user_id
    ):
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    existing = await session.scalar(
        sa.select(Task).where(Task.source_draft_revision_id == locked.draft_revision_id)
    )
    if existing is not None:
        raise IllegalTransition(locked.state, ReviewState.ACCEPTED)
    draft_subject = await session.scalar(
        sa.select(TaskDraft)
        .join(DraftRevision, DraftRevision.draft_id == TaskDraft.draft_id)
        .where(DraftRevision.revision_id == locked.draft_revision_id)
    )
    if draft_subject is None:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    base_task: Task | None = None
    fork_parent: Task | None = None
    if draft_subject.base_task_id is not None:
        # The private save's order: identity before the base task, so neither waits
        # on the other; the mint's own identity lock below is then a re-take.
        await lock_task_identity(session, draft_subject.org, draft_subject.name)
        # Authoring mutations take Task before TaskDraft so visibility/share
        # revocation serializes with writes. Approval must use the same order.
        base_task = await session.scalar(
            sa.select(Task)
            .where(Task.task_id == draft_subject.base_task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    elif draft_subject.forked_from_digest is not None:
        fork_parent = await session.scalar(
            sa.select(Task)
            .where(Task.digest == draft_subject.forked_from_digest)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if fork_parent is None:
            raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
        # A fork draft's resume locks the parent, then the identity: the same here.
        await lock_task_identity(session, draft_subject.org, draft_subject.name)
    else:
        # A new draft's private save locks the identity before the draft: the same here.
        await lock_task_identity(session, draft_subject.org, draft_subject.name)
    draft = await session.scalar(
        sa.select(TaskDraft)
        .where(TaskDraft.draft_id == draft_subject.draft_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        draft is None
        or draft.base_task_id != draft_subject.base_task_id
        or draft.forked_from_digest != draft_subject.forked_from_digest
    ):
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    revision = await session.scalar(
        sa.select(DraftRevision)
        .where(DraftRevision.revision_id == locked.draft_revision_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if revision is None:
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    gate = await session.scalar(
        sa.select(DraftRevisionGateResult)
        .where(DraftRevisionGateResult.revision_id == revision.revision_id)
        .with_for_update()
    )
    history = await session.get(GateHistory, locked.evidence_history_id)
    if (
        gate is None
        or not gate.passed
        or gate.evidence_history_id != locked.evidence_history_id
        or history is None
        or history.task_id is not None
        or history.draft_revision_id != revision.revision_id
        or history.digest != revision.harbor_digest
    ):
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    if not await _draft_check_proven(session, gate, revision, history):
        raise IllegalTransition(ReviewState.DRAFT, ReviewState.ACCEPTED)
    # Reviewed (2026-09-30): approval does not repoint custom benchmarks. Forks are
    # saved privately, not reviewed, today; the principal: a public successor will be
    # noted as a new version, not moved into anyone's benchmark.
    task, _metadata = await mint_task_from_revision(
        session,
        storage,
        draft,
        revision,
        base_task=base_task,
        fork_parent=fork_parent,
        state=ReviewState.ACCEPTED,
        refused_from=locked.state,
        check_fork_policy=False,
    )
    history.task_id = task.task_id
    session.add(
        ValidityGateResult(
            task_id=task.task_id,
            digest=revision.harbor_digest,
            nop_reward=gate.nop_reward,
            oracle_reward=gate.oracle_reward,
            canary_present=gate.canary_present,
            schema_valid=gate.schema_valid,
            quality_check_passed=gate.quality_check_passed,
            quality_check_notes=gate.quality_check_notes,
            nop_exceptions=gate.nop_exceptions,
            oracle_exceptions=gate.oracle_exceptions,
            gate_error=gate.gate_error,
            gate_error_detail=gate.gate_error_detail,
            checked_at=gate.checked_at,
            evidence_history_id=history.history_id,
        )
    )
    await session.flush()
    return task


#: The reputation counter each review decision adds to; a deleted review takes it back.
CONTRIBUTOR_COUNTERS = {
    ReviewDecision.APPROVE: Contributor.accepted_task_count,
    ReviewDecision.REJECT: Contributor.rejected_task_count,
}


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
    counter = CONTRIBUTOR_COUNTERS.get(decision)
    if counter is not None:
        # In SQL, so a draft delete's decrement committed meanwhile is not overwritten.
        await session.execute(
            sa.update(Contributor)
            .where(Contributor.user_id == contributor.user_id)
            .values({counter: counter + 1})
        )
    if decision is ReviewDecision.APPROVE and contributor.status.value == "qualifying":
        from ge_core.models.user import ContributorStatus

        contributor.status = ContributorStatus.ACTIVE
