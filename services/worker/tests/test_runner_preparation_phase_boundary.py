"""Phase checkpoints allow cancellation commits and fence the final Batch create."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from look_at_support import DEPLOYMENT, _activities, _Client, _passes
from runner_preparation_vm_slot_support import _service

from ge_api.db.tables import JobSubmission
from ge_api.services.jobs import request_job_cancellation
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.testing import HANG_GUARD_S
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.gcp_batch.testing import Harness
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.runner_images import (
    RUNNER_PREPARATION_DEADLINE,
    RunnerImageRequest,
    RunnerPreparationPending,
    runner_launch_preparation,
)
from ge_worker import store
from ge_worker.activities import job_workflow_id
from ge_worker.service import _preparation_due


async def persisted_job(session: AsyncSession, job_id) -> JobSubmission:
    """Require the job written by this SQL fixture."""
    row = await session.get(JobSubmission, job_id)
    assert row is not None
    return row












@pytest.mark.parametrize("waited", [None, RUNNER_PREPARATION_DEADLINE])
def test_no_preparation_due_time_without_a_wait_or_past_its_deadline(waited):
    """An image wait with no start or a spent deadline never wakes its row."""
    started = None if waited is None else datetime.now(UTC) - waited
    job = JobSubmission(wait_reason="runner_image", runner_image_started_at=started)
    assert _preparation_due(job) is None
