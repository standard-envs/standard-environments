"""Group and task readiness share intended slots and automatic retry settlement."""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
import test_human_reviews as fixtures

from ge_api.db.tables import JobSubmission, RunGroup
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
)
from ge_api.services import human_review_reads as reads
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
async def test_unprepared_group_and_task_share_settled_inventory(
    client, session, users, monkeypatch, bundle_storage, api_app, state, expected
):
    """Batched readiness cannot enable preparation while intended slots are pending."""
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
                execution.automatic_retry_decision = "scheduled"
                execution.automatic_retry_evaluated_at = datetime.now(UTC)
                execution.next_attempt_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.commit()
    inventory_calls = []
    original_inventory = reads._inventory_rows

    async def inventory(*args, **kwargs):
        """Count one shared inventory read across all supported group tasks."""
        inventory_calls.append((args, kwargs))
        return await original_inventory(*args, **kwargs)

    monkeypatch.setattr(reads, "_inventory_rows", inventory)
    response = await client.get(
        f"/run-groups/{group_id}/human-review", headers=as_user(fixtures.OWNER)
    )
    assert response.status_code == 200, response.text
    projected = response.json()["tasks"]
    assert len(projected) == 2 and all(task["supported"] for task in projected)
    assert len(inventory_calls) == 1
    assert len(inventory_calls[0][0]) == 2 and not inventory_calls[0][1]
    for task in projected:
        response = await client.get(
            f"/run-groups/{group_id}/human-review/{task['task_id']}",
            headers=as_user(fixtures.OWNER),
        )
        assert response.status_code == 200, response.text
        assert task["state"] == response.json()["state"]
        assert task["eligible_count"] == response.json()["eligible_count"] == 0
        assert task["intended_count"] == response.json()["intended_count"] == 2
        if task["task_id"] == str(task_id):
            assert task["state"] == expected
        assert not task["reviewed"]
