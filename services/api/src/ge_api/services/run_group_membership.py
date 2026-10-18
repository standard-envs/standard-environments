"""Which jobs ran for a run group: its launch children and every slot replacement."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa

from ge_api.db.tables import RunGroupAttemptExecution, RunGroupJob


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
