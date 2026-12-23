"""Owner deletion of a draft with everything that only exists because of it: its runs
in rounds of the owner run deletion, then its gate records, the private task versions
published from it, its revisions and the draft itself."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Contributor,
    DraftQualityCheckRun,
    DraftRevision,
    DraftRevisionGateResult,
    DraftRevisionRun,
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    JobSubmission,
    Review,
    RunGroup,
    RunGroupTaskRevision,
    Submission,
    Task,
    TaskDraft,
    Trial,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.owned_run_deletion import (
    TERMINAL_STATUSES,
    delete_owned_runs,
    freeze_deletable_runs,
    regrade_lineage,
)
from ge_api.services.review import CONTRIBUTOR_COUNTERS
from ge_api.services.run_outputs import LiveRelayStore
from ge_api.services.task_deletion import (
    DELETABLE,
    Removed,
    _blockers,
    _others,
    jobs_with_other_tasks,
    lock_versions,
    mark_removed,
    remove_version,
)
from ge_core.models.review import SEALED_STATES, ReviewState
from ge_core.ports.runner import RunStatus

_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


class DraftDeletionRefused(ValueError):
    """The draft cannot be deleted now; the message says why."""


class DraftDeletionNotFound(LookupError):
    """No such draft, or not the caller's: the same answer as the other draft routes."""


@dataclass(frozen=True, slots=True)
class DraftDeletionPreview:
    """What one confirmation deletes, and what waits for a later one."""

    preview_token: str
    expires_at: datetime
    deletable: int
    later: int
    still_running: int
    held_back: int
    revisions: int
    published_versions: list[str]
    published_task_ids: list[UUID]


@dataclass(frozen=True, slots=True)
class DraftDeletionResult:
    """One round's outcome: the draft deleted, or kept until its remaining runs go."""

    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]
    remaining: int
    outcome: Literal["deleted", "kept"]


def _revisions(draft_id: UUID) -> sa.Select[tuple[UUID]]:
    """Every revision of the draft."""
    return sa.select(DraftRevision.revision_id).where(
        DraftRevision.draft_id == draft_id
    )


def _published(draft_id: UUID) -> sa.Select[tuple[UUID]]:
    """The task versions published from one of the draft's revisions."""
    return sa.select(Task.task_id).where(
        Task.source_draft_revision_id.in_(_revisions(draft_id))
    )


def _published_job_ids(draft_id: UUID) -> sa.CompoundSelect[tuple[UUID]]:
    """The jobs that ran one of the draft's published versions."""
    published = _published(draft_id)
    return sa.union(
        sa.select(JobSubmission.job_id).where(JobSubmission.task_id.in_(published)),
        sa.select(Trial.job_id).where(Trial.task_id.in_(published)),
    )


def _bound_jobs(draft_id: UUID) -> sa.Select[tuple[UUID]]:
    """Jobs that ran the revisions themselves, excluding published versions."""
    return sa.select(DraftRevisionRun.job_id).where(
        DraftRevisionRun.revision_id.in_(_revisions(draft_id))
    )


def _job_ids(draft_id: UUID) -> sa.Select[tuple[UUID]]:
    """The harbor runs of the draft's revisions and of its published versions, with
    their regrades and retries."""
    seed = sa.union(_bound_jobs(draft_id), _published_job_ids(draft_id)).subquery()
    return regrade_lineage(sa.select(seed.c.job_id))


async def _live_gates(session: AsyncSession, draft_id: UUID) -> int:
    """The draft's gate and quality-check jobs still queued or running; the draft stays
    until they finish, as it does for its own runs."""
    revisions, published = _revisions(draft_id), _published(draft_id)
    return (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(
                JobSubmission.status.in_(_ACTIVE),
                JobSubmission.job_id.in_(
                    sa.union(
                        sa.select(ValidityGateRun.job_id).where(
                            sa.or_(
                                ValidityGateRun.draft_revision_id.in_(revisions),
                                ValidityGateRun.task_id.in_(published),
                            )
                        ),
                        sa.select(DraftQualityCheckRun.job_id).where(
                            sa.or_(
                                DraftQualityCheckRun.revision_id.in_(revisions),
                                DraftQualityCheckRun.task_id.in_(published),
                            )
                        ),
                    )
                ),
            )
        )
        or 0
    )


async def _owned(session: AsyncSession, owner_id: str, draft_id: UUID) -> TaskDraft:
    """The caller's draft, locked and freshly read, or not found."""
    draft = await session.scalar(
        sa.select(TaskDraft)
        .where(TaskDraft.draft_id == draft_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if draft is None or draft.contributor_id != owner_id:
        raise DraftDeletionNotFound(f"no draft {draft_id} of yours to delete")
    return draft


def _cleared(draft_id: UUID) -> dict[str, sa.ColumnElement[bool] | None]:
    """The references to a published version this delete removes itself."""
    return {
        "gate_history": None,
        "validity_gate_results": None,
        "validity_gate_runs": None,
        "draft_quality_check_runs": None,
        "submissions": None,
        "task_drafts": TaskDraft.draft_id == draft_id,
    }


async def _admit(session: AsyncSession, owner_id: str, draft_id: UUID) -> TaskDraft:
    """The owned draft, refused while in review, while a published version is not
    private or held by someone else, or while a published run also ran other tasks;
    an accepted submission goes with a private draft, as a closed one does."""
    draft = await _owned(session, owner_id, draft_id)
    revisions, published = _revisions(draft_id), _published(draft_id)
    in_review = await session.scalar(
        sa.select(
            sa.exists().where(
                sa.or_(
                    Submission.draft_revision_id.in_(revisions),
                    Submission.task_id.in_(published),
                ),
                Submission.state.in_(SEALED_STATES - {ReviewState.ACCEPTED}),
            )
        )
    )
    if in_review:
        raise DraftDeletionRefused(
            f"draft {draft.org}/{draft.name} has a submission in review; "
            "withdraw it or wait for the review first"
        )
    # Read fresh: a visibility change committed since the first read must refuse.
    for task in await session.scalars(
        sa.select(Task)
        .where(Task.task_id.in_(published))
        .execution_options(populate_existing=True)
    ):
        label = f"{task.org}/{task.name} v{task.version}"
        if task.visibility not in DELETABLE:
            raise DraftDeletionRefused(
                f"{label} was published from this draft and is "
                f"{task.visibility.value}; only a private version is deleted"
            )
        held = await _blockers(session, task, _cleared(draft_id))
        held += await _others(session, task.task_id, owner_id)
        if held:
            raise DraftDeletionRefused(
                f"{label} was published from this draft and is still used by "
                + ", ".join(held)
            )
    published_ids = list(await session.scalars(published))
    shared = await jobs_with_other_tasks(
        session,
        list(await session.scalars(_published_job_ids(draft_id))),
        published_ids,
    )
    # Run deletion purges whole jobs, so one that also ran another task is refused.
    if shared:
        raise DraftDeletionRefused(
            f"{shared} runs of this draft's published versions also ran other tasks; "
            "delete those runs from the runs page first"
        )
    return draft


async def _open_jobs(session: AsyncSession, draft_id: UUID) -> list[JobSubmission]:
    """The draft's harbor runs whose files have not been deleted yet."""
    return list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.job_id.in_(_job_ids(draft_id)),
                JobSubmission.kind == "harbor_run",
                JobSubmission.purged_at.is_(None),
            )
        )
    )


async def preview_draft_deletion(
    session: AsyncSession, owner_id: str, draft_id: UUID
) -> DraftDeletionPreview:
    """Counts what one confirmation deletes, freezing up to 200 deletable runs."""
    await _admit(session, owner_id, draft_id)
    jobs = await _open_jobs(session, draft_id)
    finished = [job.job_id for job in jobs if job.status in TERMINAL_STATUSES]
    token, expires_at, frozen, eligible = await freeze_deletable_runs(
        session, owner_id, finished
    )
    revisions = await session.scalar(
        sa.select(sa.func.count()).select_from(_revisions(draft_id).subquery())
    )
    published = (
        await session.scalars(
            sa.select(Task)
            .where(Task.task_id.in_(_published(draft_id)))
            .order_by(Task.version)
        )
    ).all()
    names = [f"{task.org}/{task.name} v{task.version}" for task in published]
    gates = await _live_gates(session, draft_id)
    await session.commit()
    return DraftDeletionPreview(
        preview_token=token,
        expires_at=expires_at,
        deletable=len(frozen),
        later=eligible - len(frozen),
        still_running=len(jobs) - len(finished) + gates,
        held_back=len(finished) - eligible,
        revisions=revisions or 0,
        published_versions=names,
        published_task_ids=[task.task_id for task in published],
    )


async def delete_draft(
    session: AsyncSession,
    owner_id: str,
    draft_id: UUID,
    preview_token: str,
    *,
    live_relay_store: LiveRelayStore,
    data_root: Path,
) -> DraftDeletionResult:
    """Deletes the previewed runs, then the draft and everything it alone holds once
    none of its runs is left; otherwise the draft stays for a later round."""
    await _admit(session, owner_id, draft_id)
    own_runs = set(await session.scalars(_job_ids(draft_id)))
    await session.commit()
    # The token is spent and checked first, so a refused confirm deletes nothing.
    outcome = await delete_owned_runs(
        session,
        owner_id,
        preview_token,
        live_relay_store=live_relay_store,
        data_root=data_root,
        within_job_ids=own_runs,
    )
    deleted = [UUID(str(job_id)) for job_id in outcome["deleted_job_ids"]]
    failed = [UUID(str(job_id)) for job_id in outcome["failed_job_ids"]]
    published = list(
        await session.scalars(
            sa.select(Task).where(Task.task_id.in_(_published(draft_id)))
        )
    )
    # Version locks before the draft row, the order a version save takes them in.
    await lock_versions(
        session, [(task.org, task.name, task.task_id) for task in published]
    )
    try:
        draft = await _admit(session, owner_id, draft_id)
    except DraftDeletionNotFound:
        await session.rollback()
        # A draft another confirm deleted meanwhile is gone, not kept.
        gone = await session.get(TaskDraft, draft_id) is None
        return DraftDeletionResult(deleted, failed, 0, "deleted" if gone else "kept")
    # A launch must take a foreign key lock on its revision before adding a binding.
    await session.execute(
        _revisions(draft_id).order_by(DraftRevision.revision_id).with_for_update()
    )
    remaining = len(await _open_jobs(session, draft_id)) + await _live_gates(
        session, draft_id
    )
    if remaining:
        await session.commit()
        return DraftDeletionResult(deleted, failed, remaining, "kept")
    try:
        await _remove(session, draft, published)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise DraftDeletionRefused("the draft changed; preview again") from exc
    return DraftDeletionResult(deleted, failed, 0, "deleted")


async def _uncount_reviews(session: AsyncSession, submissions: sa.Select) -> None:
    """Take each deleted review's decision back off its contributor's counts; an earned
    status stays, since a reviewer granted it."""
    counted = await session.execute(
        sa.select(Submission.contributor_id, Review.decision, sa.func.count())
        .join(Review, Review.submission_id == Submission.submission_id)
        .where(
            Submission.submission_id.in_(submissions),
            Review.decision.in_(CONTRIBUTOR_COUNTERS),
        )
        .group_by(Submission.contributor_id, Review.decision)
    )
    for contributor_id, decision, reviews in counted:
        column = CONTRIBUTOR_COUNTERS[decision]
        await session.execute(
            sa.update(Contributor)
            .where(Contributor.user_id == contributor_id)
            .values({column: sa.func.greatest(column - reviews, 0)})
        )


async def _keep_runs_private(session: AsyncSession, draft_id: UUID) -> None:
    """Preserve privacy on the surviving rows before deleting the draft bindings."""
    pins = sa.select(RunGroupTaskRevision.group_id).where(
        RunGroupTaskRevision.revision_id.in_(_revisions(draft_id))
    )
    for group in await session.scalars(
        sa.select(RunGroup)
        .options(load_only(RunGroup.owner_only))
        .where(RunGroup.group_id.in_(pins))
        .order_by(RunGroup.group_id)
        .with_for_update()
    ):
        group.owner_only = True
    jobs = []
    for job in await session.scalars(
        sa.select(JobSubmission)
        .options(load_only(JobSubmission.task_id, JobSubmission.harbor_job_config))
        .where(JobSubmission.job_id.in_(regrade_lineage(_bound_jobs(draft_id))))
        .order_by(JobSubmission.job_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ):
        # A lone draft has no task to open its runs through once the binding goes.
        if job.task_id is not None:
            job.harbor_job_config = {**job.harbor_job_config, "owner_only": True}
            jobs.append(job.job_id)
    if jobs:
        for trial in await session.scalars(
            sa.select(Trial)
            .options(load_only(Trial.owner_only))
            .where(Trial.job_id == sa.any_(uuid_array(jobs)))
            .order_by(Trial.trial_id)
            .with_for_update(key_share=True)
        ):
            trial.owner_only = True
    await session.flush()


async def _remove(
    session: AsyncSession, draft: TaskDraft, published: list[Task]
) -> None:
    """Delete the draft's records child before parent, its published versions, then
    the draft with its revisions; the append-only triggers allow it only here."""
    await session.execute(sa.text("SELECT set_config('ge.draft_delete', 'on', true)"))
    await _keep_runs_private(session, draft.draft_id)
    revisions = _revisions(draft.draft_id)
    tasks = [task.task_id for task in published]
    histories = sa.select(GateHistory.history_id).where(
        sa.or_(
            GateHistory.draft_revision_id.in_(revisions),
            GateHistory.task_id.in_(tasks),
        )
    )
    rungs = sa.select(GateHistoryRung.history_rung_id).where(
        GateHistoryRung.history_id.in_(histories)
    )
    await _uncount_reviews(
        session,
        sa.select(Submission.submission_id).where(
            sa.or_(
                Submission.draft_revision_id.in_(revisions),
                Submission.task_id.in_(tasks),
            )
        ),
    )
    for statement in (
        # Review note (PR 892): a closed (rejected or withdrawn) submission goes with
        # its draft and its reviews by cascade, as the plan's Q2 settled; only an open
        # one refuses the delete, in `_admit`.
        sa.delete(Submission).where(
            sa.or_(
                Submission.draft_revision_id.in_(revisions),
                Submission.task_id.in_(tasks),
            )
        ),
        sa.delete(DraftRevisionGateResult).where(
            DraftRevisionGateResult.revision_id.in_(revisions)
        ),
        sa.delete(ValidityGateResult).where(ValidityGateResult.task_id.in_(tasks)),
        sa.delete(DraftQualityCheckRun).where(
            sa.or_(
                DraftQualityCheckRun.revision_id.in_(revisions),
                DraftQualityCheckRun.task_id.in_(tasks),
            )
        ),
        sa.delete(GateHistoryTrial).where(GateHistoryTrial.history_rung_id.in_(rungs)),
        sa.delete(GateHistoryRung).where(GateHistoryRung.history_id.in_(histories)),
        sa.delete(GateHistory).where(GateHistory.history_id.in_(histories)),
        sa.delete(ValidityGateRun).where(
            sa.or_(
                ValidityGateRun.draft_revision_id.in_(revisions),
                ValidityGateRun.task_id.in_(tasks),
            )
        ),
        sa.delete(DraftRevisionRun).where(DraftRevisionRun.revision_id.in_(revisions)),
        sa.delete(RunGroupTaskRevision).where(
            RunGroupTaskRevision.revision_id.in_(revisions)
        ),
    ):
        await session.execute(statement)
    # The draft row goes before its published versions, since it may name one as its
    # base; its own revision keys are deferred to the commit.
    await session.delete(draft)
    await session.flush()
    removed: list[Removed] = []
    for task in published:
        await remove_version(session, task, removed)
    await mark_removed(session, removed)
    # The versions go before the revisions they were published from, which they pin.
    await session.flush()
    await session.execute(
        sa.delete(DraftRevision).where(DraftRevision.draft_id == draft.draft_id)
    )
