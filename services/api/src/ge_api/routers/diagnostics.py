"""Version-bound diagnostic evidence for one visible task."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, status

from ge_api.db.tables import Task
from ge_api.deps import CurrentUser, DbSession
from ge_api.diagnostic_schemas import TaskDiagnosticsRead
from ge_api.services.diagnostics import read_diagnostics
from ge_api.services.visibility import visible_to

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get(
    "/{task_id}/diagnostics",
    response_model=TaskDiagnosticsRead,
    summary="Measured diagnostics for one exact task version",
)
async def get_task_diagnostics(
    principal: CurrentUser, session: DbSession, task_id: UUID
) -> TaskDiagnosticsRead:
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no task {task_id}"
        )
    return await read_diagnostics(session, task)
