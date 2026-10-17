"""Run retry controls follow current task execution access."""

from uuid import UUID

import pytest
from test_benchmark_sharing_execution import _grant
from test_custom_benchmarks_api import ADMIN, OWNER, STRANGER, _benchmark_with_forks

from ge_api.db.tables import TaskShare
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("independent_share", [False, True])
async def test_run_retry_capability_tracks_downgrade(
    client, session, users, independent_share
):
    """Downgrades remove retry controls unless another task grant permits execution."""
    benchmark_id, tasks = await _benchmark_with_forks(session, client, 1)
    task = tasks[0]
    task.archive_digest = task.digest
    grant = await _grant(session, benchmark_id, True)
    created = await client.post(
        "/jobs",
        headers=as_user(STRANGER),
        json={"task_id": str(task.task_id), "agents": ["nop"]},
    )
    assert created.status_code == 202, created.text
    job_id = UUID(created.json()["job_id"])

    async def capability(user):
        """Read the actual runs projection for the submitted job."""
        response = await client.get("/runs", headers=as_user(user))
        assert response.status_code == 200, response.text
        row = next(
            row for row in response.json()["items"] if row["job_id"] == str(job_id)
        )
        return row["can_retry_agent"]

    assert await capability(STRANGER) is True
    assert await capability(ADMIN) is False
    grant.can_edit = False
    if independent_share:
        task.visibility = TaskVisibility.SHARED
        session.add(
            TaskShare(
                task_id=task.task_id, user_id=STRANGER, can_edit=False, granted_by=OWNER
            )
        )
    await session.flush()
    assert await capability(STRANGER) is independent_share
