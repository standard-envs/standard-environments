"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import ADMIN, STRANGER
from dataset_reads_api_support import (
    two_publications,  # noqa: F401 (fixture)
)
from run_groups_api_support import USER
from test_run_audience_keys import READER

from ge_api.db.tables import JobSubmission, Trial

EVERYONE = (USER, READER, STRANGER, ADMIN)


async def _make_private(session, job_id: UUID) -> None:
    """Turn a run owner-only as `trial_analysis` does to its config, with every trial
    marked the way the re-ingest upsert then records it."""
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    job.harbor_job_config = {**job.harbor_job_config, "owner_only": True}
    await session.execute(
        sa.update(Trial).where(Trial.job_id == job_id).values(owner_only=True)
    )
    await session.commit()


async def _purge(session, job_id: UUID) -> None:
    """Stamp the run purged, as `run_purge` does once its files are deleted."""
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    job.purged_at = datetime.now(UTC)
    await session.commit()
