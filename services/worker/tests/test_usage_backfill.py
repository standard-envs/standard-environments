"""The backfill rebuilds pre-metering compute as ordinary, flagged usage records."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    ComputeUsageAttempt,
    ComputeUsageClose,
)
from ge_core.adapters.cloud_run_jobs import JobShape

SEPT = datetime(2026, 9, 14, 16, tzinfo=UTC)
NOW = datetime(2026, 10, 18, tzinfo=UTC)
SHAPE = JobShape("ge-plugin-run", "us-east1", Decimal(2), 8192)


async def _counts(sessions) -> tuple[int, int]:  # noqa: ANN001
    """How many attempts and closes the books hold."""
    async with sessions() as session:
        attempts = await session.scalar(
            sa.select(sa.func.count(ComputeUsageAttempt.attempt_id))
        )
        closes = await session.scalar(
            sa.select(sa.func.count(ComputeUsageClose.attempt_id))
        )
    return int(attempts or 0), int(closes or 0)


async def test_the_template_is_read_as_the_batch_worker_account(monkeypatch) -> None:
    """Production run, 2026-10-18: the VM's own account got `run.jobs.get` denied on
    `ge-plugin-run`; the shape is read as the account live plugin runs use."""
    from types import SimpleNamespace

    from ge_worker import usage_backfill

    seen: dict[str, object] = {}

    async def credentials(settings: object) -> str:
        """The impersonated Batch worker account."""
        return "batch-worker"

    class _Jobs:
        """The plugin job, answering its template shape."""

        async def shape(self) -> JobShape:
            """The recorded shape."""
            return SHAPE

    def jobs(worker: object, creds: object) -> _Jobs:
        """Note the credentials the job is called with."""
        seen["credentials"] = creds
        return _Jobs()

    monkeypatch.setattr(usage_backfill, "gcp_worker_credentials", credentials)
    monkeypatch.setattr(usage_backfill, "plugin_run_jobs", jobs)

    worker = SimpleNamespace(plugin_run_project="general-envs-poc-20260824")
    assert await usage_backfill.current_shape(worker, object()) == SHAPE
    assert seen == {"credentials": "batch-worker"}


@pytest.mark.parametrize(
    ("execution", "key"),
    [
        (
            "projects/p/locations/us-east1/jobs/ge-plugin-batch-abc",
            "ge-plugin-batch-abc",
        ),
        ("ge-plugin-batch-abc", "ge-plugin-batch-abc"),
        (
            "projects/p/locations/us-east1/jobs/ge-plugin-run/executions/x-1",
            "plugin_run:a1",
        ),
        (None, "plugin_run:a1"),
    ],
    ids=["batch-name", "batch-id", "cloud-run", "none"],
)
def test_a_batch_plugin_run_is_keyed_by_its_batch_job(execution, key) -> None:
    """Batch labels its VM `batch-job-id` with the job's id, which bill lines match on,
    as a trial's are; a Cloud Run execution keeps its run's key (PR 1773 review)."""
    from ge_worker.metering import plugin_run_attempt_key

    assert plugin_run_attempt_key("a1", execution) == key
