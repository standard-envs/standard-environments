"""Task and trial visibility predicates plus share-management rules."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, aliased

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    DraftRevisionRun,
    JobSubmission,
    RunGroup,
    Task,
    TaskShare,
    Trial,
)
from ge_api.db.tables.skill2env import Skill2EnvTaskOrigin
from ge_api.services.benchmark_access import directly_shared_job, shared_job
from ge_api.services.task_access import (
    runnable_to as runnable_to,
)
from ge_api.services.task_access import (
    shared_task,
)
from ge_api.services.task_access import (
    visible_to as visible_to,
)
from ge_api.services.task_share_invalidation import (
    publish_task_share_invalidation,
)
from ge_api.services.trial_stream_auth_cache import (
    invalidate_trial_stream_authorization,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import NOT_USER_SETTABLE, TaskVisibility
from ge_core.ports.identity import Principal


class VisibilityForbidden(PermissionError):
    """A forbidden visibility value or task-sharing operation."""


_TRIAL_STREAM_INVALIDATION_PENDING = "trial_stream_invalidation_pending"


@event.listens_for(Session, "after_commit")
def _invalidate_trial_stream_authorization_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    for key in session.info.pop(_TRIAL_STREAM_INVALIDATION_PENDING, set()):
        invalidate_trial_stream_authorization(key)


@event.listens_for(Session, "after_rollback")
def _discard_trial_stream_authorization_after_rollback(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_TRIAL_STREAM_INVALIDATION_PENDING, None)


def _invalidate_trial_stream_authorization_for_write(
    session: AsyncSession, *, task_id: UUID, user_id: str
) -> None:
    key = (user_id, task_id)
    invalidate_trial_stream_authorization(key)
    pending = session.sync_session.info.setdefault(
        _TRIAL_STREAM_INVALIDATION_PENDING, set()
    )
    pending.add(key)


def private_job(job: JobSubmission) -> bool:
    """Whether a frozen run record carries owner-only skill instructions."""
    record = (job.harbor_job_config or {}).get("skill_overlay")
    return (job.harbor_job_config or {}).get("owner_only") is True or (
        isinstance(record, dict) and record.get("owner_only") is True
    )


def job_evidence_allowed(principal: Principal | None) -> sa.ColumnElement[bool]:
    """Private skill execution evidence stays with its submitter."""
    private = sa.or_(
        sa.func.coalesce(
            JobSubmission.harbor_job_config["owner_only"].as_boolean(), False
        ),
        sa.func.coalesce(
            JobSubmission.harbor_job_config["skill_overlay"]["owner_only"].as_boolean(),
            False,
        ),
    )
    return sa.or_(
        sa.func.coalesce(private, False).is_(False),
        JobSubmission.submitted_by == principal.user_id if principal else sa.false(),
    )


def run_group_evidence_allowed(
    principal: Principal, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Owner-only group metadata is visible only to its submitting principal."""
    return sa.or_(group.owner_only.is_(False), group.submitted_by == principal.user_id)


def trial_evidence_allowed(principal: Principal) -> sa.ColumnElement[bool]:
    """Persisted trial privacy survives removal of its job or refinement history."""
    foreign_job = (
        sa.exists()
        .where(JobSubmission.job_id == Trial.job_id, ~job_evidence_allowed(principal))
        .correlate(Trial)
    )
    return sa.and_(
        sa.or_(Trial.owner_only.is_(False), Trial.submitted_by == principal.user_id),
        ~foreign_job,
    )


def _own_or_public(principal: Principal) -> tuple[sa.ColumnElement[bool], ...]:
    """The trial grants that need no shared-run lineage: own trials, public tasks'."""
    return Trial.submitted_by == principal.user_id, public_task_trial_clause()


def _trial_readable_to(principal: Principal, *, direct: bool) -> sa.ColumnElement[bool]:
    """Compose retained evidence grants with canonical direct or inherited jobs."""
    allowed = trial_evidence_allowed(principal)
    if principal.is_admin:
        return allowed
    shared = directly_shared_job if direct else shared_job
    return sa.and_(
        allowed,
        sa.or_(
            *_own_or_public(principal),
            shared(principal, Trial.job_id),
            grades_own_run(principal),
        ),
    )


def trial_readable_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Authorize retained trial access independently of whether its job was purged."""
    return _trial_readable_to(principal, direct=False)


async def readable_trial(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    *,
    populate_existing: bool = False,
) -> Trial | None:
    """Read one atomically authorized row, falling back for inherited grants."""
    query = (
        sa.select(Trial)
        .where(Trial.trial_id == trial_id)
        .execution_options(populate_existing=populate_existing)
    )
    trial = await session.scalar(
        query.where(_trial_readable_to(principal, direct=True))
    )
    if trial is not None:
        return trial
    return await session.scalar(query.where(trial_readable_to(principal)))


def grades_own_run(principal: Principal) -> sa.Exists:
    """A judge's additional grading of a run the caller owns, whoever added the judge:
    an owner sees every grading of their run (principal, 2026-10-23)."""
    graded = aliased(Trial)
    return (
        sa.exists()
        .where(
            JobSubmission.job_id == Trial.job_id,
            JobSubmission.adds_grade,
            graded.trial_id == JobSubmission.retry_of_trial_id,
            graded.submitted_by == principal.user_id,
        )
        .correlate(Trial)
    )


def _unpurged() -> sa.ColumnElement[bool]:
    """The trial's job has not been purged."""
    return ~sa.exists().where(
        JobSubmission.job_id == Trial.job_id, JobSubmission.purged_at.is_not(None)
    ).correlate(Trial)


def trial_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Return readable trials whose jobs remain in the caller's run projections."""
    if principal.is_admin:
        return trial_readable_to(principal)
    return sa.and_(_unpurged(), trial_readable_to(principal))


def _trial_directly_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Keep the nonrecursive grant subset subject to the original purge rules."""
    readable = _trial_readable_to(principal, direct=True)
    return readable if principal.is_admin else sa.and_(_unpurged(), readable)


async def trial_is_visible(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> bool:
    """Check one visible trial with the original EXISTS fallback for inherited grants."""
    if await session.scalar(
        sa.select(
            sa.exists().where(
                Trial.trial_id == trial_id, _trial_directly_visible_to(principal)
            )
        )
    ):
        return True
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    Trial.trial_id == trial_id, trial_visible_to(principal)
                )
            )
        )
    )


async def visible_trial_ids(
    session: AsyncSession, principal: Principal, trial_ids: set[UUID]
) -> set[UUID]:
    """Authorize the entire requested population in one sufficient or full snapshot."""
    if not trial_ids:
        return set()
    query = sa.select(Trial.trial_id).where(Trial.trial_id.in_(trial_ids))
    allowed = set(
        await session.scalars(query.where(_trial_directly_visible_to(principal)))
    )
    if allowed == trial_ids:
        return allowed
    # A fallback must replace the whole snapshot: grants may change between reads.
    return set(await session.scalars(query.where(trial_visible_to(principal))))


def trial_plainly_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """The part of `trial_visible_to` that builds no shared-run lineage; a trial it
    admits is visible, so a set check needs the lineage only for those it leaves."""
    if principal.is_admin:
        return trial_visible_to(principal)
    return sa.and_(
        _unpurged(),
        trial_evidence_allowed(principal),
        sa.or_(*_own_or_public(principal)),
    )


def public_task_clause() -> sa.ColumnElement[bool]:
    """Return the task states whose trials may enter public run projections."""
    return sa.or_(
        Task.visibility == TaskVisibility.BENCHMARK,
        sa.and_(
            Task.visibility == TaskVisibility.LISTED,
            Task.state == ReviewState.ACCEPTED,
        ),
    )


def campaign_readable() -> sa.ColumnElement[bool]:
    """What any signed-in viewer reads, by REST or the replica: a started campaign on a
    benchmark whose members are all still public."""
    hidden_member = sa.exists().where(
        CanonicalDatasetTask.dataset_id == Campaign.dataset_id,
        Task.task_id == CanonicalDatasetTask.task_id,
        Task.digest == CanonicalDatasetTask.task_digest,
        ~public_task_clause(),
    )
    return sa.and_(Campaign.status != "starting", ~hidden_member.correlate(Campaign))


def campaign_job(
    job_id: UUID | sa.ColumnExpressionArgument[UUID | None],
) -> sa.ColumnElement[bool]:
    """A job a readable campaign's board links to, open to every signed-in user."""
    return sa.exists().where(
        CampaignTask.job_id == job_id,
        Campaign.campaign_id == CampaignTask.campaign_id,
        campaign_readable(),
    )


def ran_a_draft(job_id: sa.ColumnExpressionArgument[UUID | None]) -> sa.Exists:
    """Whether the job ran a draft revision, which stays its submitter's even in a
    public member's slot."""
    return sa.exists().where(DraftRevisionRun.job_id == job_id)


def public_task_trial_clause() -> sa.ColumnElement[bool]:
    """THE public-task set (benchmark, or listed+accepted) for Trial rows;
    shared so trials/traces/runs cannot drift apart again (PR 102)."""
    return sa.exists().where(
        sa.and_(
            Task.task_id == Trial.task_id,
            Trial.owner_only.is_(False),
            ~sa.exists()
            .where(JobSubmission.job_id == Trial.job_id, ~job_evidence_allowed(None))
            .correlate(Trial),
            ~ran_a_draft(Trial.job_id).correlate(Trial),
            ~sa.exists()
            .where(
                Skill2EnvTaskOrigin.task_id == Trial.task_id,
                Skill2EnvTaskOrigin.security_approved_at.is_(None),
            )
            .correlate(Trial),
            public_task_clause(),
        )
    )


async def may_edit(session: AsyncSession, task: Task, principal: Principal) -> bool:
    """Return whether *principal* may edit *task*."""
    if principal.is_admin or task.contributor_id == principal.user_id:
        return True
    if await session.scalar(sa.select(shared_task(principal, task.task_id, edit=True))):
        return True
    if task.visibility is not TaskVisibility.COLLABORATIVE:
        # The ladder rung and share grant must agree, so other visibility
        # values leave can_edit dormant.
        return False
    can_edit = await session.scalar(
        sa.select(TaskShare.can_edit).where(
            TaskShare.task_id == task.task_id,
            TaskShare.user_id == principal.user_id,
        )
    )
    return bool(can_edit)


async def _locked_task(session: AsyncSession, task: Task) -> Task:
    locked = await session.scalar(
        sa.select(Task)
        .where(Task.task_id == task.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise RuntimeError(f"task {task.task_id} disappeared during visibility update")
    return locked


def assert_user_settable(value: TaskVisibility) -> None:
    """Refuse visibility values that record outcomes instead of preferences."""
    if value in NOT_USER_SETTABLE:
        legal = sorted(v.value for v in TaskVisibility if v not in NOT_USER_SETTABLE)
        raise VisibilityForbidden(
            f"{value.value!r} is not a value a user may set: it records an "
            f"outcome (curation, an accepted review, or an RFQ submission) "
            f"rather than a preference. Settable values are {legal}."
        )


async def set_visibility(
    session: AsyncSession,
    task: Task,
    principal: Principal,
    visibility: TaskVisibility,
) -> Task:
    """Move a task along the visibility ladder as its author or an admin."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may change its visibility"
        )
    assert_user_settable(visibility)
    if visibility is not TaskVisibility.PRIVATE:
        await _require_security_approval(session, task.task_id)
    task.visibility = visibility
    await session.flush()
    return task


async def grant_share(
    session: AsyncSession,
    task: Task,
    principal: Principal,
    user_id: str,
    *,
    can_edit: bool = False,
) -> TaskShare:
    """Idempotently share one task version with one user."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may share it"
        )
    await _require_security_approval(session, task.task_id)
    if user_id == task.contributor_id:
        raise VisibilityForbidden(
            "the author already has full access; sharing with them is a no-op "
            "that would make the grant list misleading"
        )

    share = await session.get(TaskShare, (task.task_id, user_id))
    if share is None:
        share = TaskShare(
            task_id=task.task_id,
            user_id=user_id,
            can_edit=can_edit,
            granted_by=principal.user_id,
        )
        session.add(share)
    else:
        share.can_edit = can_edit
        share.granted_by = principal.user_id
    await session.flush()
    _invalidate_trial_stream_authorization_for_write(
        session, task_id=task.task_id, user_id=user_id
    )
    await publish_task_share_invalidation(
        session, task_id=task.task_id, user_id=user_id
    )
    return share


async def revoke_share(
    session: AsyncSession, task: Task, principal: Principal, user_id: str
) -> bool:
    """Withdraw a share. Returns False when there was nothing to withdraw."""
    task = await _locked_task(session, task)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise VisibilityForbidden(
            "only the contributor who authored a task version may revoke a share of it"
        )
    result = await session.execute(
        sa.delete(TaskShare).where(
            TaskShare.task_id == task.task_id, TaskShare.user_id == user_id
        )
    )
    await session.flush()
    removed = bool(cast(CursorResult[Any], result).rowcount)
    if removed:
        _invalidate_trial_stream_authorization_for_write(
            session, task_id=task.task_id, user_id=user_id
        )
        await publish_task_share_invalidation(
            session, task_id=task.task_id, user_id=user_id
        )
    return removed


async def _require_security_approval(session: AsyncSession, task_id: UUID) -> None:
    """Require the separate security decision before exposing a generated version."""
    # test_skill2env_portfolio covers public/share refusal and private run visibility.
    origin = await session.get(Skill2EnvTaskOrigin, task_id)
    if origin is not None and origin.security_approved_at is None:
        raise VisibilityForbidden(
            "Skill2Env sharing requires a security approval; request sharing first"
        )
