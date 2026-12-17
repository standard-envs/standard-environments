"""Which jobs ran for a run group: its launch children and every slot replacement."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa

from ge_api.db.tables import RunGroupAttemptExecution, RunGroupJob, TrialOutcome

#: The two tables linking jobs to run groups: launched children and slot executions.
MEMBERSHIP_TABLES: tuple[type[RunGroupJob] | type[RunGroupAttemptExecution], ...] = (
    RunGroupJob,
    RunGroupAttemptExecution,
)


def group_job_membership(*, group_ids: Any = None, job_ids: Any = None) -> sa.Subquery:
    """`(group_id, task_id, job_id)` per launched child and slot execution, filtered in
    each arm; a replacement is only in `run_group_attempt_executions`."""

    def arm(table: Any) -> sa.Select[Any]:
        """One source table's rows, with the filters applied before the union."""
        statement = sa.select(table.group_id, table.task_id, table.job_id)
        if group_ids is not None:
            statement = statement.where(table.group_id.in_(group_ids))
        if job_ids is not None:
            statement = statement.where(table.job_id.in_(job_ids))
        return statement

    return sa.union(*(arm(table) for table in MEMBERSHIP_TABLES)).subquery(
        "group_job_membership"
    )


def credited_membership(job_ids: Any, *, group_ids: Any = None) -> sa.Subquery:
    """`(group_id, job_id)` for each of *job_ids* a run holds, or whose trial outcome
    roots in a job it holds, the run the leaderboard credits a regrade's evidence to."""
    members = group_job_membership(group_ids=group_ids, job_ids=job_ids)
    regraded = (
        sa.select(TrialOutcome.job_id, TrialOutcome.root_agent_job_id)
        .where(TrialOutcome.job_id.in_(job_ids))
        .subquery("regraded")
    )
    roots = group_job_membership(
        group_ids=group_ids, job_ids=sa.select(regraded.c.root_agent_job_id)
    )
    return sa.union(
        sa.select(members.c.group_id, members.c.job_id),
        sa.select(roots.c.group_id, regraded.c.job_id).join(
            regraded, regraded.c.root_agent_job_id == roots.c.job_id
        ),
    ).subquery("credited_membership")
