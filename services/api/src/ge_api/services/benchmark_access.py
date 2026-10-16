"""Scoped benchmark grants shared by task and evaluation authorization."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmark,
    CustomBenchmarkShare,
    CustomBenchmarkTask,
)
from ge_api.db.tables.skill2env import Skill2EnvTaskOrigin
from ge_core.ports.identity import Principal, Role


def benchmark_grant(
    principal: Principal, benchmark_id: Any, *, edit: bool = False
) -> sa.ColumnElement[bool]:
    """Match a live grant for this exact account and benchmark."""
    clauses = [
        CustomBenchmarkShare.benchmark_id == benchmark_id,
        CustomBenchmarkShare.user_id == principal.user_id,
    ]
    if edit:
        clauses.append(CustomBenchmarkShare.can_edit.is_(True))
    return sa.select(1).where(*clauses).correlate_except(CustomBenchmarkShare).exists()


def benchmark_access(
    principal: Principal, *, edit: bool = False
) -> sa.ColumnElement[bool]:
    """Owners and operators retain access; other accounts need an explicit grant."""
    if principal.is_admin:
        return sa.true()
    return sa.or_(
        CustomBenchmark.owner_id == principal.user_id,
        benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=edit),
    )


def shared_task(
    principal: Principal, task_id: Any = Task.task_id, *, edit: bool = False
) -> sa.ColumnElement[bool]:
    """Grant member reads; edits also require contributor or operator authority."""
    if edit and not (principal.is_admin or principal.role is Role.CONTRIBUTOR):
        return sa.false()
    return (
        sa.select(1)
        .select_from(CustomBenchmarkTask)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(
            CustomBenchmarkTask.task_id == task_id,
            sa.and_(
                CustomBenchmark.archived_at.is_(None),
                CustomBenchmark.deletion_started_at.is_(None),
            )
            if edit
            else sa.true(),
            ~sa.select(1)
            .where(
                Skill2EnvTaskOrigin.task_id == CustomBenchmarkTask.task_id,
                Skill2EnvTaskOrigin.security_approved_at.is_(None),
            )
            .correlate_except(Skill2EnvTaskOrigin)
            .exists(),
            benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=edit),
        )
        .correlate_except(CustomBenchmarkTask, CustomBenchmark)
        .exists()
    )


async def lock_task_benchmark_grants(
    session: AsyncSession, task: Task, principal: Principal
) -> None:
    """Hold granting benchmark rows through a foreign task write and its final check."""
    if principal.is_admin or task.contributor_id == principal.user_id:
        return
    await session.execute(
        sa.select(CustomBenchmark.benchmark_id)
        .join(
            CustomBenchmarkTask,
            CustomBenchmarkTask.benchmark_id == CustomBenchmark.benchmark_id,
        )
        .where(
            CustomBenchmarkTask.task_id == task.task_id,
            benchmark_grant(principal, CustomBenchmark.benchmark_id, edit=True),
        )
        .order_by(CustomBenchmark.benchmark_id)
        .with_for_update(of=CustomBenchmark)
    )


def shared_group(principal: Principal, group: Any = RunGroup) -> sa.ColumnElement[bool]:
    """Share committed evaluations without exposing private draft revisions."""
    unapproved = (
        sa.select(1)
        .select_from(RunGroupTask)
        .join(Skill2EnvTaskOrigin, Skill2EnvTaskOrigin.task_id == RunGroupTask.task_id)
        .where(
            RunGroupTask.group_id == group.group_id,
            Skill2EnvTaskOrigin.security_approved_at.is_(None),
        )
        .correlate_except(RunGroupTask, Skill2EnvTaskOrigin)
        .exists()
    )
    return sa.and_(
        group.owner_only.is_(False),
        ~sa.select(1)
        .where(RunGroupTaskRevision.group_id == group.group_id)
        .correlate_except(RunGroupTaskRevision)
        .exists(),
        sa.select(1)
        .where(
            CustomBenchmark.benchmark_id == group.custom_benchmark_id,
            sa.or_(
                CustomBenchmark.owner_id == principal.user_id,
                sa.and_(
                    benchmark_grant(principal, CustomBenchmark.benchmark_id),
                    ~unapproved,
                ),
            ),
        )
        .correlate_except(CustomBenchmark)
        .exists(),
    )


def benchmark_evaluation_access(
    principal: Principal, group: Any = RunGroup
) -> sa.ColumnElement[bool]:
    """Read benchmark scores under existing owner/operator or current sharing access."""
    if principal.is_admin:
        return sa.true()
    return sa.or_(
        group.submitted_by == principal.user_id, shared_group(principal, group)
    )


def shared_job(principal: Principal, job_id: Any) -> sa.ColumnElement[bool]:
    """Share pinned retries; a changed task version requires independent read access."""
    from ge_api.services.visibility import visible_to

    # Review premise disproved: lineage is not evaluated per visible result row.
    # Local EXPLAIN with 5,002 seed jobs, 500 descendants and 500 job reports
    # kept Recursive Union and CTE Scan loops=1 for job and report reads.
    initial = sa.union(
        sa.select(RunGroupJob.job_id, JobSubmission.task_id)
        .select_from(RunGroupJob)
        .join(JobSubmission, JobSubmission.job_id == RunGroupJob.job_id)
        .join(RunGroup, RunGroup.group_id == RunGroupJob.group_id)
        .where(shared_group(principal)),
        sa.select(RunGroupAttemptExecution.job_id, JobSubmission.task_id)
        .select_from(RunGroupAttemptExecution)
        .join(JobSubmission, JobSubmission.job_id == RunGroupAttemptExecution.job_id)
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptExecution.group_id)
        .where(shared_group(principal)),
    ).subquery()
    lineage = sa.select(initial.c.job_id, initial.c.task_id).cte(recursive=True)
    child = aliased(JobSubmission)
    source_trial = aliased(Trial)
    readable_task = (
        sa.select(1)
        .where(Task.task_id == child.task_id, visible_to(principal))
        .correlate(child)
        .exists()
    )
    lineage = lineage.union(
        sa.select(child.job_id, child.task_id)
        .select_from(lineage)
        .outerjoin(source_trial, source_trial.job_id == lineage.c.job_id)
        .join(
            child,
            sa.or_(
                child.retry_of_job_id == lineage.c.job_id,
                child.source_agent_job_id == lineage.c.job_id,
                child.retry_of_trial_id == source_trial.trial_id,
            ),
        )
        .where(
            sa.or_(
                child.task_id.is_not_distinct_from(lineage.c.task_id),
                # Legacy aggregate jobs identify an exact source version by trial.
                sa.and_(
                    lineage.c.task_id.is_(None),
                    child.retry_of_trial_id == source_trial.trial_id,
                    child.task_id == source_trial.task_id,
                ),
                readable_task,
            )
        )
    )
    return job_id.in_(sa.select(lineage.c.job_id))


async def may_read_shared_group(
    session: AsyncSession, group: RunGroup | None, principal: Principal
) -> bool:
    """Check current grants on every read so revocation needs no identity refresh."""
    if group is None or group.owner_only:
        return False
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    RunGroup.group_id == group.group_id, shared_group(principal)
                )
            )
        )
    )


def shared_analysis(principal: Principal) -> sa.ColumnElement[bool]:
    """A report is shared only through its group or all of its named execution jobs."""
    from ge_api.db.tables import Analysis, AnalysisJob

    group = (
        sa.select(1)
        .where(RunGroup.group_id == Analysis.group_id, shared_group(principal))
        .correlate_except(RunGroup)
        .exists()
    )
    named = (
        sa.select(1)
        .where(AnalysisJob.analysis_id == Analysis.analysis_id)
        .correlate_except(AnalysisJob)
        .exists()
    )
    foreign = (
        sa.select(1)
        .where(
            AnalysisJob.analysis_id == Analysis.analysis_id,
            ~shared_job(principal, AnalysisJob.job_id),
        )
        .correlate_except(AnalysisJob)
        .exists()
    )
    return sa.and_(
        Analysis.owner_only.is_(False), sa.or_(group, sa.and_(named, ~foreign))
    )


async def may_save_private_task(
    session: AsyncSession, task: Task, principal: Principal
) -> bool:
    """Owners and explicit benchmark editors may save a private task's next version."""
    from ge_core.models.task import TaskVisibility

    return task.visibility is TaskVisibility.PRIVATE and (
        task.contributor_id == principal.user_id
        or bool(
            await session.scalar(
                sa.select(shared_task(principal, task.task_id, edit=True))
            )
        )
    )
