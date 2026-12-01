"""Exercise retained-score, recovery and owned run deletion boundaries."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _member, _publication, _run, _score
from run_groups_api_support import _benchmark, _request
from skill2env_support import generated_task
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import JobSubmission, Trial, TrialReward, User
from ge_api.schemas import RunGroupSubmitRequest
from ge_api.services import owned_run_deletion as deletion
from ge_api.services import run_group_retries as recovery
from ge_api.services import trial_analysis as analysis
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.run_groups import finalize_run_group, prepare_run_group
from ge_api.services.trial_policy import authoritative_trial, completed_graded_run
from ge_api.testing import drain_score_queue
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


async def no_outputs(*args):
    """Keep external deletion hermetic while exercising actual database commits."""
    return 0


async def scored_private_run(session, task, *, source=None, newer=0):
    """Write a finished private regrade with the same grade shape the ingest writes."""
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    job.submitted_at = datetime.now(UTC) + timedelta(seconds=newer)
    if source is not None:
        job.retry_of_trial_id = source.trial_id
        job.source_agent_job_id = source.job_id
    trial = await _score(session, job, task, seed=uuid4().hex, value=0.5 + 0.1 * newer)
    await session.flush()
    return job, trial


@pytest.mark.parametrize("regrades", [1, 2])
async def test_deleting_latest_regrade_restores_surviving_score(
    session, users, tmp_path, monkeypatch, regrades
):
    """Actual owner deletion leaves the preceding retained grade authoritative."""
    task = await generated_task(session, users)
    original_job, original_trial = await scored_private_run(session, task)
    grades = [(original_job, original_trial)]
    for index in range(regrades):
        grades.append(
            await scored_private_run(
                session, task, source=original_trial, newer=index + 1
            )
        )
    selected, selected_trial = grades[-1]
    preview = await deletion.preview_owned_deletion(
        session, OWNER.user_id, [selected.job_id]
    )
    monkeypatch.setattr(deletion, "_purge_bucket", no_outputs)
    monkeypatch.setattr(deletion, "_purge_local", no_outputs)
    result = await deletion.delete_owned_runs(
        session,
        OWNER.user_id,
        preview["preview_token"],
        live_relay_store=no_outputs,
        data_root=tmp_path,
    )
    assert result["deleted_job_ids"] == [selected.job_id]
    assert not await session.scalar(
        sa.select(TrialReward.trial_id).where(
            TrialReward.trial_id == selected_trial.trial_id
        )
    )
    remaining = list(
        await session.scalars(
            sa.select(Trial.trial_id)
            .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .where(
                Trial.trial_id.in_([trial.trial_id for _, trial in grades]),
                JobSubmission.purged_at.is_(None),
                authoritative_trial(Trial),
            )
        )
    )
    assert remaining == [grades[-2][1].trial_id]


@pytest.mark.parametrize("purged", [False, True])
async def test_analysis_readiness_matches_retained_artifact_admission(
    session, users, purged
):
    """An output path on a tombstoned job never advertises runnable analysis."""
    task = await generated_task(session, users)
    job, trial = await scored_private_run(session, task)
    job.output_dir = "/fixture/retained"
    job.purged_at = datetime.now(UTC) if purged else None
    trial.agent_name, trial.model_name = "nop", "nop"
    await session.flush()
    ready = await analysis.trial_analysis_readiness(
        session, trial, user_id=OWNER.user_id
    )
    assert ready.artifact_available is ready.runnable is (not purged)
    assert ready.blocked_code == ("artifact_unavailable" if purged else None)


async def recoverable_group(session):
    """Use actual group finalization to persist one failed child awaiting ingestion."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = RunGroupSubmitRequest.model_validate(
        _request(dataset_id, tasks, key=uuid4().hex)
    )
    prepared = await prepare_run_group(session, OWNER, request)
    source = JobSubmission(
        submitted_by=OWNER.user_id,
        task_id=tasks[0].task_id,
        kind="harbor_run",
        status=RunStatus.FAILED,
        terminal_status=RunStatus.SUCCEEDED,
        harbor_job_config={"agents": [{"name": "nop"}], "n_attempts": 4},
        credentials=[],
        env=[],
        sandbox_images=[],
        gateway_route=None,
        model_route=None,
    )
    session.add(source)
    await session.flush()
    group = await finalize_run_group(session, OWNER, request, prepared, [source])
    await session.flush()
    return group, source


async def test_recoverable_current_group_child_cannot_be_deleted(session, users):
    """Retain group results until their interrupted processing resumes."""
    group, source = await recoverable_group(session)
    with pytest.raises(ValueError, match="select only"):
        await deletion.preview_owned_deletion(session, OWNER.user_id, [source.job_id])
    result = await recovery.recover_run_group_results(session, group.group_id, OWNER)
    assert result.recovered_job_ids == (source.job_id,)
    assert source.status is RunStatus.RUNNING and source.purged_at is None


async def blocked(observer, waiter, holder):
    """Wait for the exact PostgreSQL blocking relationship before releasing a writer."""
    async with asyncio.timeout(5):
        while holder not in await observer.scalar(
            sa.select(sa.func.pg_blocking_pids(waiter))
        ):
            await asyncio.sleep(0.01)


async def test_result_recovery_refuses_purge_committed_during_lock_wait(
    isolated_engine,
):
    """A cached recovery candidate cannot be resurrected after a tombstone commits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=OWNER.user_id, role=OWNER.role),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.flush()
        group, source = await recoverable_group(seed)
        group_id, job_id = group.group_id, source.job_id
        await seed.commit()
    async with factory() as purging, factory() as accepting, factory() as observer:
        stale = await accepting.get(JobSubmission, job_id)
        assert stale.purged_at is None
        await purging.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .with_for_update()
        )
        source = await purging.get(JobSubmission, job_id)
        source.purged_at = datetime.now(UTC)
        await purging.flush()
        holder = await purging.scalar(sa.text("SELECT pg_backend_pid()"))
        waiter = await accepting.scalar(sa.text("SELECT pg_backend_pid()"))
        pending = asyncio.create_task(
            recovery.recover_run_group_results(accepting, group_id, OWNER)
        )
        try:
            await blocked(observer, waiter, holder)
            await purging.commit()
            result = await asyncio.wait_for(pending, 5)
            await accepting.commit()
            assert result.recovered_job_ids == ()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await purging.rollback()
    async with factory() as check:
        source = await check.get(JobSubmission, job_id)
        assert source.status is RunStatus.FAILED and source.purged_at is not None


@pytest.mark.parametrize(
    "visibility,graded",
    [
        (TaskVisibility.BENCHMARK, True),
        (TaskVisibility.PRIVATE, True),
        (TaskVisibility.BENCHMARK, False),
    ],
)
async def test_owner_deletion_preserves_public_canonical_grades(
    session, users, visibility, graded
):
    """Only completed public canonical scores are protected from owner selection."""
    dataset = await _publication(
        session, name="protected", seed=uuid4().hex, task_count=1
    )
    task = await _member(
        session,
        dataset,
        ordinal=0,
        seed=uuid4().hex,
        visibility=visibility,
        provenance=(
            TaskProvenance.CONTRIBUTED
            if visibility is TaskVisibility.PRIVATE
            else TaskProvenance.BENCHMARK_REFERENCE
        ),
    )
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    if graded:
        await _score(
            session, job, task, seed=uuid4().hex, config_version="0.156.1", value=0.25
        )
        await session.flush()
        assert await session.scalar(
            sa.select(JobSubmission.job_id).where(
                JobSubmission.job_id == job.job_id, completed_graded_run()
            )
        )
    if visibility is TaskVisibility.BENCHMARK and graded:
        await drain_score_queue(session)
        before = await dataset_leaderboard(
            session,
            None,
            dataset,
            limit=20,
            offset=0,
            incomplete_offset=0,
            missing_limit=20,
            missing_offset=0,
        )
        assert before.total == 1
        with pytest.raises(ValueError, match="select only"):
            await deletion.preview_owned_deletion(session, OWNER.user_id, [job.job_id])
        await drain_score_queue(session)
        after = await dataset_leaderboard(
            session,
            None,
            dataset,
            limit=20,
            offset=0,
            incomplete_offset=0,
            missing_limit=20,
            missing_offset=0,
        )
        assert after == before
    else:
        preview = await deletion.preview_owned_deletion(
            session, OWNER.user_id, [job.job_id]
        )
        assert preview["job_ids"] == [job.job_id]


async def test_owner_confirmation_is_distinct_from_admin_retention(session, users):
    """Explicit recent-run selection does not alter the automatic sweep age gate."""
    from ge_api.services.run_purge import RunPurgeFilterValues, eligible_job_ids

    task = await generated_task(session, users)
    job = await _run(session, task, status=RunStatus.FAILED)
    job.finished_at = datetime.now(UTC)
    await session.flush()
    preview = await deletion.preview_owned_deletion(
        session, OWNER.user_id, [job.job_id]
    )
    assert preview["job_ids"] == [job.job_id]
    sweep = await eligible_job_ids(
        session,
        RunPurgeFilterValues(
            statuses=frozenset({RunStatus.FAILED}), lanes=None, older_than_days=0
        ),
    )
    assert job.job_id not in sweep
