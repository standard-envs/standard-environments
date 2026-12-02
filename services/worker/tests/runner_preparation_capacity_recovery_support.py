"""Preparation waits free VM capacity and preserve failure before cancellation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner, make_service
from run_group_concurrency_support import _seed_capped_group

from ge_api.db.tables import JobSubmission
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.runner_images import RunnerPreparationFailed, prepare_before_launch
from ge_worker import store
from ge_worker.service import JobService, PollOutcome
from ge_worker.settings import WorkerSettings
from ge_worker.testing import (
    select_runner_policy,
    synthetic_preparation_identity,
    synthetic_runner_request,
)


def _held_handle(
    job_id: UUID,
    *,
    phase: BatchPhase = BatchPhase.GRADER,
    quota: bool = False,
    job_name: str | None = None,
    reservation: str | None = None,
    reservation_state: str | None = None,
) -> str:
    """Write the durable no-allocation phase hold produced by GCP preparation."""
    live = PhaseRecord(
        runner_preparation_held_at=datetime.now(UTC),
        quota_held_at=datetime.now(UTC) if quota else None,
        job_name=job_name,
        reservation=reservation,
        reservation_state=reservation_state,
    )
    return GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="us-east1",
        bucket="b",
        phase=phase,
        agent=live
        if phase is BatchPhase.AGENT
        else PhaseRecord(job_name="old-agent", state="SUCCEEDED"),
        grader=live if phase is BatchPhase.GRADER else None,
    ).model_dump_json()






class _CrashAfterProviderCancellation(BaseException):
    """Stop the activity between the external side effect and its next DB commit."""


def _polling_service(factory):
    """Exercise actual polling and owned-session fencing without external services."""
    service = JobService.__new__(JobService)
    service._sessionmaker = factory
    service._preview_outputs = {}
    service._schedule_live_preview = lambda _: None
    service._retire_live_if_terminal = lambda *_: None
    service._prepare_runner_image = AsyncMock(
        side_effect=RunnerPreparationFailed("build refused permanently")
    )

    async def phase_status(_, handle, *, session=None):
        """Enter the real worker preparation callback at a GCP phase boundary."""
        await prepare_before_launch()
        raise AssertionError("failed preparation reached launch")

    service._runner_status = phase_status
    return service


async def _running_row(factory):
    """Commit a launched GCP row in the shape a following poll activity reads."""
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "original-owner"
        row.external_ref = _held_handle(row.job_id)
        await session.commit()
        return row.job_id








