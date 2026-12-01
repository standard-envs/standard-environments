"""A report's readers after its run changes: a private run whose submitter was deleted
still hides it, and a purge hides it from nobody."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from analyses_api_support import GZIP, _report
from custom_benchmark_rounds_api_support import ADMIN, STRANGER
from custom_benchmark_rounds_api_support import _benchmark as _custom_benchmark
from custom_benchmark_rounds_api_support import _group as _custom_group
from dataset_reads_api_support import (
    _stored_round,
    two_publications,  # noqa: F401 (fixture)
)
from group_void_rerun_support import _shared_job
from run_groups_api_support import USER
from test_run_audience_keys import READER

from ge_api.db.tables import CompletedRound, JobSubmission, Trial
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility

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


async def _shared_group(session) -> tuple[UUID, UUID]:
    """USER's group on a published benchmark, which READER reads as a share, and its
    one source run."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    job, _trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.5,), voids=0
    )
    await session.commit()
    return group.group_id, job.job_id


async def _round(session, dataset_id: UUID) -> tuple[UUID, UUID]:
    """A stored round of the dataset and the run behind its first member trial."""
    stored = await _stored_round(session, dataset_id)
    row = await session.get(CompletedRound, stored.round_id)
    assert row is not None
    trial = await session.get(Trial, row.member_trial_ids[0])
    assert trial is not None
    return row.round_id, trial.job_id


async def _publish(client, target: str, user: str, root: Path):
    """Upload a report on *target* (a group, a round or a job) as *user*."""
    path = (
        f"/rounds/{target.removeprefix('round=')}/analyses?producer=run-analysis"
        if target.startswith("round=")
        else f"/analyses?{target}&producer=run-analysis"
    )
    return await client.post(
        path,
        content=_report(root / uuid4().hex),
        headers={**as_user(user), **GZIP},
    )


async def _readers(client, analysis_id: str) -> set[str]:
    """The users who open the report and its summary file."""
    seen = set()
    for user in EVERYONE:
        url = f"/analyses/{analysis_id}"
        opened = await client.get(url, headers=as_user(user))
        summary = await client.get(
            f"{url}/files/content?path=SUMMARY.md", headers=as_user(user)
        )
        assert opened.status_code in (200, 404), opened.text
        assert summary.status_code == opened.status_code, (user, summary.text)
        if opened.status_code == 200:
            seen.add(user)
    return seen
