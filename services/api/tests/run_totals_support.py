"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    _benchmark,
    _group,
)

from ge_api.db.tables import ScoreRefreshQueue
from ge_api.services.score_projection import project_family
from ge_api.testing import as_user
from ge_core.models.task import TaskProvenance, TaskVisibility


async def _public_family(session):
    """One benchmark-visible task, so other users' runs are listed to a viewer."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    task.provenance = TaskProvenance.BENCHMARK_REFERENCE
    await session.flush()
    return task, await _group(session, benchmark, tasks)


async def _project(session, task):
    """Store the family's outcomes and leave its queue drained, as the worker does."""
    await project_family(session, task.org, task.name)
    await session.execute(
        sa.delete(ScoreRefreshQueue).where(
            ScoreRefreshQueue.task_org == task.org,
            ScoreRefreshQueue.task_name == task.name,
        )
    )


async def _page(client, task, user, limit):
    """The by-tasks page for `task` as `user` sees it."""
    response = await client.post(
        "/runs/by-tasks",
        headers=as_user(user),
        json={"task_ids": [str(task.task_id)], "limit": limit},
    )
    assert response.status_code == 200, response.text
    return response.json()["tasks"][0]
