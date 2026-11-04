"""Which jobs ran for a run group: its launch children and every slot replacement."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa

from ge_api.db.tables import RunGroupAttemptExecution, RunGroupJob, TrialOutcome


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

    return sa.union(arm(RunGroupJob), arm(RunGroupAttemptExecution)).subquery(
        "group_job_membership"
    )


def credited_job_ids(membership: sa.Subquery) -> sa.CompoundSelect:
    """*membership*'s jobs plus each regrade whose trial outcome roots in one of them,
    since the leaderboard credits a regrade's evidence to the run it regraded."""
    members = sa.select(membership.c.job_id)
    regrades = sa.select(TrialOutcome.job_id).where(
        TrialOutcome.root_agent_job_id.in_(members)
    )
    return sa.union(members, regrades)
