"""The shared inventory names each entity used by readiness and preparation."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
)
from ge_api.services.human_review_access import _final, _inventory_rows, _Scope
from ge_core.ports.runner import RunStatus


async def test_inventory_preserves_named_entities_and_retry_settlement():
    """Each row keeps its group and task, and settles on its own job and retry state."""
    group_id, task_id, slot_id, job_id = (uuid4() for _ in range(4))
    group = RunGroup(
        group_id=group_id, target_count=1, retry_max_retries=1, submitted_by="owner"
    )
    task = RunGroupTask(group_id=group_id, task_id=task_id, review_snapshot={})
    slot = RunGroupAttemptSlot(
        slot_id=slot_id, group_id=group_id, task_id=task_id, target_ordinal=0
    )
    current = RunGroupAttemptCurrentExecution(
        slot_id=slot_id, attempt_number=2, job_id=job_id
    )
    execution = RunGroupAttemptExecution(
        slot_id=slot_id, attempt_number=2, automatic_retry_decision=None
    )
    job = JobSubmission(job_id=job_id, status=RunStatus.FAILED)
    target = RunGroupTarget(
        group_id=group_id, ordinal=0, harness="codex", model_name="fixture"
    )
    version = Task(task_id=task_id, org="fixture", name="task", version=2)
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [
                    (group, task, slot, current, execution, job, target, version)
                ]
            )
        )
    )

    [row] = await _inventory_rows(
        session,
        _Scope(None, "owner", "prod", "owner:owner:deployment:prod"),
        [("fixture", "task")],
    )

    assert row.group is group
    assert row.task is task
    assert row.slot is slot
    assert row.current_execution is current
    assert row.execution is execution
    assert row.job is job
    assert row.target is target
    assert row.version is version and row.family == ("fixture", "task")
    assert not _final(row)
    execution.automatic_retry_decision = "exhausted"
    assert _final(row)
    # A replacement keeps this time after it runs; its job says whether it is pending.
    execution.next_attempt_at = datetime.now(UTC)
    assert _final(row)
    job.status = RunStatus.PENDING
    assert not _final(row)
    job.status = RunStatus.SUCCEEDED
    assert _final(row)
    execution.next_attempt_at = None
    job.status = RunStatus.RUNNING
    assert not _final(row)
    job.status = RunStatus.SUCCEEDED
    assert _final(row)
