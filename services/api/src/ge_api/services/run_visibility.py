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

from ge_api.db.tables import JobSubmission, Task, TaskRunReturn, Trial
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
    returned_fork,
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
                sa.or_(Task.visibility == TaskVisibility.BENCHMARK, returned_fork()),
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
                    returned_fork(),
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


def counted_trials(builder: Principal | None) -> sa.ColumnElement[bool]:
    """The trials a board built as *builder* counts: those it may read, or the community
    pool's (`public_task_trial_clause`) for a public board (None)."""
    if builder is None:
        return public_task_trial_clause()
    return trial_visible_to(builder)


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


def returned_fork_ids(
    org: sa.SQLColumnExpression[str], name: sa.SQLColumnExpression[str]
) -> sa.Select:
    """The `task_id` of each fork whose runs were returned to this `org/name`."""
    return (
        sa.select(TaskRunReturn.fork_task_id)
        .where(TaskRunReturn.parent_org == org, TaskRunReturn.parent_name == name)
        .correlate_except(TaskRunReturn)
    )


def pinned_version_of(ran: Any, pinned: Any) -> sa.ColumnElement[bool]:
    """Whether the `Task` row *pinned* is *ran*'s task at the same version or a newer
    one: a dataset pinning *pinned* counts runs of *ran*."""
    return sa.and_(
        pinned.org == ran.org,
        pinned.name == ran.name,
        pinned.version >= ran.version,
    )


def run_family(name: str) -> sa.Subquery:
    """One row per task and the family its runs count under, for `pinned_version_of`;
    a returned fork gets a second row as its parent, at the parent's version."""
    # Keep this a union of two plain tables. A COALESCE over an outer join hid the
    # family index on `tasks` and made production boards three to seven times slower.
    return sa.union_all(
        sa.select(Task.task_id, Task.digest, Task.org, Task.name, Task.version),
        sa.select(
            TaskRunReturn.fork_task_id,
            TaskRunReturn.fork_digest,
            TaskRunReturn.parent_org,
            TaskRunReturn.parent_name,
            TaskRunReturn.parent_version,
        ),
    ).subquery(name)


async def task_graded_counts(
    session: AsyncSession, principal: Principal | None, tasks: Iterable[Task]
) -> dict[tuple[str, str], tuple[int, int]]:
    """Visible completed graded runs and their authoritative trials per `org/name`, on
    any version or returned fork, in one statement; a family with no run is absent."""
    families = sorted({(task.org, task.name) for task in tasks})
    if not families:
        return {}
    version = aliased(Task)
    graded = (
        JobSubmission.kind == HARBOR_RUN_KIND,
        completed_graded_run(),
        JobSubmission.purged_at.is_(None),
        job_visible_to(principal),
        ~replaced_by_retry(),
    )
    jobs = sa.union_all(
        sa.select(version.org, version.name, JobSubmission.job_id)
        .join_from(version, JobSubmission, JobSubmission.task_id == version.task_id)
        .where(sa.tuple_(version.org, version.name).in_(families), *graded),
        sa.select(
            TaskRunReturn.parent_org, TaskRunReturn.parent_name, JobSubmission.job_id
        )
        .join_from(
            TaskRunReturn,
            JobSubmission,
            JobSubmission.task_id == TaskRunReturn.fork_task_id,
        )
        .where(
            sa.tuple_(TaskRunReturn.parent_org, TaskRunReturn.parent_name).in_(
                families
            ),
            *graded,
        ),
    ).cte("graded_jobs")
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
