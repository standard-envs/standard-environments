"""Telling a live Task QA session's workflow its row is going: a delete leaves no look
to find, so the delete names the workflow and the commit that removes the row sends."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import wake_runs_on_commit
from ge_api.db.tables.task_qa import TaskQaSession
from ge_core.run_plugins import task_qa_workflow_id


async def wake_sessions_going(session: AsyncSession, benchmark_id: UUID) -> None:
    """After this commit, wake the live sessions of *benchmark_id*, which its delete
    cascades away; each workflow reads its row gone and stops its run. No other delete
    reaches a live run: saved analyses and a running analysis both refuse it first."""
    live = await session.execute(
        sa.select(TaskQaSession.session_id, TaskQaSession.generation).where(
            TaskQaSession.benchmark_id == benchmark_id,
            TaskQaSession.status.in_(("starting", "running")),
            TaskQaSession.execution.is_not(None),
        )
    )
    wake_runs_on_commit(
        session.sync_session, [task_qa_workflow_id(*row) for row in live.all()]
    )
