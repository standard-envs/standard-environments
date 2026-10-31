"""Shared visibility predicate for persisted run jobs.

Kept separate from ``services.runs`` so dataset aggregates can use the exact
same audience rule without creating a runs <-> dataset_reads import cycle.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import JobSubmission, Task, Trial
from ge_api.db.tables.skill2env import Skill2EnvTaskOrigin
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.benchmark_access import shared_job
from ge_api.services.trial_policy import (
    authoritative_trial,
    completed_graded_run,
    counted_trial,
)
from ge_api.services.visibility import (
    job_evidence_allowed,
    public_task_trial_clause,
    ran_a_draft,
    trial_visible_to,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal

HARBOR_RUN_KIND = "harbor_run"


def job_visible_to(principal: Principal | None) -> sa.ColumnElement[bool]:
    """Jobs submitted by the caller, or jobs attached to a public task.

    A visitor (None) sees only completed, graded runs of benchmark tasks."""
    generated = (
        sa.exists()
        .where(
            Skill2EnvTaskOrigin.task_id == JobSubmission.task_id,
            Skill2EnvTaskOrigin.security_approved_at.is_(None),
        )
        .correlate(JobSubmission)
    )
    draft = ran_a_draft(JobSubmission.job_id).correlate(JobSubmission)
    if principal is None:
        return sa.and_(
            sa.exists()
            .where(
                Task.task_id == JobSubmission.task_id,
                Task.visibility == TaskVisibility.BENCHMARK,
            )
            .correlate(JobSubmission),
            completed_graded_run(),
            JobSubmission.purged_at.is_(None),
            job_evidence_allowed(principal),
            ~generated,
            ~draft,
        )
    if principal.is_admin:
        return job_evidence_allowed(principal)
    own = JobSubmission.submitted_by == principal.user_id
    # Load-bearing: an outer query may join Task; this correlate keeps the
    # EXISTS's Task local instead of binding it to that outer FROM.
    public_task = (
        sa.exists()
        .where(
            sa.and_(
                Task.task_id == JobSubmission.task_id,
                sa.or_(
                    Task.visibility == TaskVisibility.BENCHMARK,
                    sa.and_(
                        Task.visibility == TaskVisibility.LISTED,
                        Task.state == ReviewState.ACCEPTED,
                    ),
                ),
            )
        )
        .correlate(JobSubmission)
    )
    return sa.and_(
        job_evidence_allowed(principal),
        sa.or_(
            own,
            shared_job(principal, JobSubmission.job_id),
            sa.and_(public_task, ~generated, ~draft),
        ),
    )


def task_versions(
    org: sa.SQLColumnExpression[str], name: sa.SQLColumnExpression[str]
) -> sa.Select:
    """Every version's `task_id` sharing this `org/name`: one task, tracked across
    the versions an import or a fork review writes."""
    version = aliased(Task)
    # Correlated: an outer `Task` passed in stays the enclosing row, never a new FROM.
    return (
        sa.select(version.task_id)
        .where(version.org == org, version.name == name)
        .correlate_except(version)
    )


def pinned_version_of(ran: Any, pinned: Any) -> sa.ColumnElement[bool]:
    """Whether the `Task` row *pinned* is *ran*'s task at the same version or a newer
    one: a dataset pinning *pinned* counts runs of *ran*."""
    return sa.and_(
        pinned.org == ran.org,
        pinned.name == ran.name,
        pinned.version >= ran.version,
    )


async def task_graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[Task]
) -> dict[tuple[str, str], tuple[int, int]]:
    """Visible completed graded runs and their authoritative trials per `org/name`, on
    any version, in one statement; a family with no run is absent."""
    families = sorted({(task.org, task.name) for task in tasks})
    if not families:
        return {}
    version = aliased(Task)
    jobs = (
        sa.select(version.org, version.name, JobSubmission.job_id)
        .join_from(version, JobSubmission, JobSubmission.task_id == version.task_id)
        .where(
            sa.tuple_(version.org, version.name).in_(families),
            JobSubmission.kind == HARBOR_RUN_KIND,
            completed_graded_run(),
            JobSubmission.purged_at.is_(None),
            job_visible_to(principal),
            ~replaced_by_retry(),
        )
        .cte("graded_jobs")
    )
    family = (jobs.c.org, jobs.c.name)
    runs = (
        sa.select(*family, sa.func.count(jobs.c.job_id).label("counted"))
        .group_by(*family)
        .subquery("graded_runs")
    )
    trials = (
        sa.select(*family, sa.func.count(Trial.trial_id).label("counted"))
        .join_from(jobs, Trial, Trial.job_id == jobs.c.job_id)
        .where(
            authoritative_trial(Trial),
            counted_trial(Trial),
            trial_visible_to(principal) if principal else public_task_trial_clause(),
        )
        .group_by(*family)
        .subquery("graded_trials")
    )
    rows = await session.execute(
        sa.select(
            runs.c.org,
            runs.c.name,
            runs.c.counted,
            sa.func.coalesce(trials.c.counted, 0),
        ).outerjoin(
            trials, sa.and_(trials.c.org == runs.c.org, trials.c.name == runs.c.name)
        )
    )
    return {(org, name): (run, trial) for org, name, run, trial in rows.all()}
