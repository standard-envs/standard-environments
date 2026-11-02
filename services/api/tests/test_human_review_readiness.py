"""Group and task readiness share intended slots and automatic retry settlement."""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
import test_human_reviews as fixtures

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupTask
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
)
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize(
    "state,expected",
    [
        ("running", "collecting_runs"),
        ("missing_current", "collecting_runs"),
        ("retry_unevaluated", "collecting_runs"),
        ("retry_scheduled", "collecting_runs"),
        ("failed_settled", "awaiting_preparation"),
        ("succeeded", "awaiting_preparation"),
    ],
)
async def test_an_unprepared_task_reads_its_settled_inventory(
    client, session, users, monkeypatch, bundle_storage, api_app, state, expected
):
    """Readiness cannot enable preparation while intended slots are pending."""
    original_custom = fixtures._custom

    async def custom(*args, **kwargs):
        """Capture real review contracts on every selected task before launch."""
        benchmark, tasks, body = await original_custom(*args, **kwargs)
        for task in tasks:
            task.review_metadata = {"metadata": {"human_review": fixtures.DESCRIPTOR}}
        return benchmark, tasks, body

    monkeypatch.setattr(fixtures, "_custom", custom)
    _, group_id, task_id, rows = await fixtures._cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        task_count=2,
        finish=state not in {"running", "missing_current"},
    )
    selected = [row for row in rows if row[0].task_id == task_id]
    if state == "missing_current":
        await session.execute(
            sa.delete(RunGroupAttemptCurrentExecution).where(
                RunGroupAttemptCurrentExecution.slot_id == selected[0][0].slot_id
            )
        )
    elif state.startswith("retry_") or state == "failed_settled":
        group = await session.get(RunGroup, group_id)
        group.retry_max_retries = 0 if state == "failed_settled" else 1
        for slot, current, _ in selected:
            job = await session.get(JobSubmission, current.job_id)
            job.status = RunStatus.FAILED
            execution = await session.get(
                RunGroupAttemptExecution, (slot.slot_id, current.attempt_number)
            )
            if state == "retry_scheduled":
                job.status = RunStatus.PENDING
                execution.next_attempt_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.commit()
    task_ids = list(
        await session.scalars(
            sa.select(RunGroupTask.task_id).where(RunGroupTask.group_id == group_id)
        )
    )
    assert len(task_ids) == 2
    for listed in task_ids:
        response = await client.get(
            f"/run-groups/{group_id}/human-review/{listed}",
            headers=as_user(fixtures.OWNER),
        )
        assert response.status_code == 200, response.text
        read = response.json()
        assert (read["eligible_count"], read["intended_count"]) == (0, 2)
        if listed == task_id:
            assert read["state"] == expected
        assert read["presentation_id"] is None
