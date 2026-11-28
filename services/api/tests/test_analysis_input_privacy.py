"""A report's readers after its run changes: a private run whose submitter was deleted
still hides it, and a purge hides it from nobody."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_groups_api_support import USER
from test_analyses_api import GZIP, _job, _report
from test_custom_benchmark_rounds_api import ADMIN, STRANGER
from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
from test_custom_benchmark_rounds_api import _group as _custom_group
from test_dataset_reads_api import (
    _stored_round,
    two_publications,  # noqa: F401 (fixture)
)
from test_group_void_rerun import _shared_job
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


async def test_a_private_run_whose_submitter_was_deleted_still_hides_its_report(
    client, session, users, tmp_path: Path
) -> None:
    """A run with no trials that turns private hides its report from an admin, also
    once deleting its submitter's account nulls the run's `submitted_by`."""
    job_id = (await _job(session, USER)).job_id
    published = await _publish(client, f"job_id={job_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert ADMIN in await _readers(client, analysis_id)

    await _make_private(session, job_id)
    assert ADMIN not in await _readers(client, analysis_id)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(submitted_by=None)
    )
    await session.commit()
    assert ADMIN not in await _readers(client, analysis_id)


async def test_a_purge_after_publish_hides_no_report_from_its_readers(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """A purge deletes a run's files, not what was published over it: a report with
    no private input keeps every reader it had, on a published benchmark, everyone."""
    group_id, group_job_id = await _shared_group(session)
    round_id, member_job_id = await _round(session, two_publications["alpha"])
    readers = {}
    for target, expected in (
        (f"group_id={group_id}", set(EVERYONE)),
        (f"round={round_id}", set(EVERYONE)),
        (f"job_id={group_job_id}", set(EVERYONE)),
    ):
        response = await _publish(client, target, USER, tmp_path)
        assert response.status_code == 201, (target, response.text)
        readers[response.json()["analysis_id"]] = expected
    for analysis_id, expected in readers.items():
        assert await _readers(client, analysis_id) == expected

    await _purge(session, group_job_id)
    await _purge(session, member_job_id)

    for analysis_id, expected in readers.items():
        assert await _readers(client, analysis_id) == expected
