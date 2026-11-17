"""Signalling a run workflow whose row a delete removes: a deleted row holds no look,
so the delete names the workflow and its commit signals it."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode

from ge_api.db.session import wake_runs_on_commit
from ge_api.db.tables import Analysis
from ge_api.db.tables.task_qa import TaskQaSession
from ge_core.run_plugins import task_qa_workflow_id
from ge_core.scrubber import scrub

logger = logging.getLogger(__name__)

#: The start pass that wakes workflows whose row a delete removed, in logs and as the
#: key of its one retry, in the API and in the worker.
DELETED_ROWS_PASS = "deleted rows start pass"


async def wake_sessions_going(session: AsyncSession, benchmark_id: UUID) -> None:
    """Wake *benchmark_id*'s sessions after this commit, which cascades them away; an
    open workflow reads its row gone and stops its run; a closed one is not found."""
    # Every status: a session that went idle may have a workflow not yet through its
    # cleanup. No other delete reaches a live run: benchmark (`_refuse_pinned_reports`)
    # and task (`task_deletion`) deletes refuse while an analysis exists, an analysis
    # delete refuses a queued one (`may_delete`).
    sessions = await session.execute(
        sa.select(TaskQaSession.session_id, TaskQaSession.generation).where(
            TaskQaSession.benchmark_id == benchmark_id
        )
    )
    wake_runs_on_commit(
        session.sync_session, [task_qa_workflow_id(*row) for row in sessions.all()]
    )


async def wake_open_runs_without_rows(
    client: Client, task_queue: str, sessions: async_sessionmaker[AsyncSession]
) -> int:
    """Wake the open plugin-run and Task QA workflows on *task_queue* whose row is gone;
    returns how many woke. A failed listing or wake raises, so a start pass retries."""
    query = (
        f"TaskQueue = '{task_queue}' AND ExecutionStatus = 'Running'"
        " AND WorkflowType IN ('PluginRunWorkflow', 'TaskQaWorkflow')"
    )
    listed = [run.id async for run in client.list_workflows(query)]
    if not listed:
        return 0
    # Both ids carry the row's key second: `plugin-run/<id>`, `task-qa/<id>/<n>`.
    keys = {workflow_id: UUID(workflow_id.split("/")[1]) for workflow_id in listed}
    ids = list(keys.values())
    async with sessions() as session:
        kept = set(
            await session.scalars(
                sa.select(Analysis.analysis_id)
                .where(Analysis.analysis_id.in_(ids))
                .union_all(
                    sa.select(TaskQaSession.session_id).where(
                        TaskQaSession.session_id.in_(ids)
                    )
                )
            )
        )
    gone = [workflow_id for workflow_id, key in keys.items() if key not in kept]
    woken = await asyncio.gather(
        *(_wake_open(client, workflow_id) for workflow_id in gone)
    )
    if failed := woken.count(None):
        raise RuntimeError(f"{failed} of {len(gone)} wakes failed")
    return woken.count(True)


async def _wake_open(client: Client, workflow_id: str) -> bool | None:
    """Signal one workflow: True when woken, False when it had already closed, and None
    when Temporal refused."""
    try:
        await client.get_workflow_handle(workflow_id).signal("wake")
    except RPCError as exc:
        if exc.status is RPCStatusCode.NOT_FOUND:
            return False
        logger.warning("wake %s failed: %s", workflow_id, scrub(exc.message))
        return None
    return True
