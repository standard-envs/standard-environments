"""Worker preparation frees activity slots and persists exact unstarted state."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobSubmission, PreparationBuild
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import HOLD_RETRY, JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy

pytest_plugins = ["test_worker_runner_preparation"]


@pytest.mark.parametrize("age", [timedelta(minutes=44), timedelta(minutes=46)])
async def test_formatted_digest_absence_uses_original_deadline(preparation, age):
    """Registry propagation waits preserve the original deadline and exact build."""
    service, job, runner, client, session, _ = preparation
    job.status = RunStatus.RUNNING
    job.runner_image_started_at = datetime.now(UTC) - age
    original = job.runner_image_started_at
    runner._probe_mock.side_effect = [
        "runner_image_behind_contract: old",
        f"runner_image_missing: {client.runner_image_result.return_value}; "
        "repoint GE_GCPBATCH__RUNNER_IMAGE at a readable digest",
    ]
    if age > timedelta(minutes=45):
        from ge_core.runner_images import RunnerPreparationFailed

        with pytest.raises(RunnerPreparationFailed, match="exceeded 45 minutes"):
            await service._prepare_runner_image(session, job)
    else:
        assert await service._prepare_runner_image(session, job) == HOLD_RETRY
    assert job.runner_image_started_at == original
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()








async def test_unrelated_launch_request_error_keeps_its_type(preparation):
    """Unrelated request metadata errors retain their original launch classification."""
    service, job, runner, _, session, _ = preparation

    def invalid_source(provider):
        """Model an unrelated source-metadata exception during request construction."""
        raise ValueError("runner source metadata unavailable")

    runner.runner_image_request = invalid_source
    with pytest.raises(
        ValueError, match="runner source metadata unavailable"
    ) as failure:
        await service._prepared_launch_runner(job, session)
    assert type(failure.value) is ValueError
