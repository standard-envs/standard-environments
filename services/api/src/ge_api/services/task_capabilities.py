"""Read-only execution, gate and private-save capabilities for visible tasks."""

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.services.benchmark_access import may_save_private_task
from ge_api.services.task_access import may_run_task, runnable_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class TaskCapabilities:
    """Independent execution, gate-spend and private-version save permissions."""

    can_run: bool
    can_run_gate: bool
    can_save_private: bool


async def read_task_capabilities(
    session: AsyncSession, task: Task, principal: Principal
) -> TaskCapabilities:
    """Project current permissions without checking save grants for superseded tasks."""
    return TaskCapabilities(
        can_run=bool(
            await session.scalar(
                sa.select(runnable_to(principal)).where(Task.task_id == task.task_id)
            )
        ),
        can_run_gate=may_run_task(principal, task),
        can_save_private=task.superseded_by_task_id is None
        and await may_save_private_task(session, task, principal),
    )
