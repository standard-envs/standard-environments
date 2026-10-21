"""Exercise retained-score, recovery, cancellation and intake error boundaries."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from run_groups_api_support import _benchmark, _request
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_dataset_reads_api import _member, _publication, _run, _score
from test_skill2env_portfolio import generated_task

from ge_api.db.tables import JobSubmission, Trial, TrialReward, User
from ge_api.db.tables.skill2env import Skill2EnvGeneration, Skill2EnvTaskOrigin
from ge_api.routers import skill2env as routes
from ge_api.schemas import RunGroupSubmitRequest
from ge_api.services import owned_run_deletion as deletion
from ge_api.services import run_group_retries as recovery
from ge_api.services import trial_analysis as analysis
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.run_groups import finalize_run_group, prepare_run_group
from ge_api.services.trial_policy import authoritative_trial, completed_graded_run
from ge_api.testing import as_user, drain_score_queue
from ge_core.config import Skill2EnvSettings, StorageSettings
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.plugins.skill2env.contracts import CandidateResult
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
PIN = "registry.example/egress@sha256:" + "e" * 64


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


async def test_generation_cancel_waiter_refreshes_worker_terminal_receipt(
    isolated_engine,
):
    """The owner receives the worker's committed status without a late cancel marker."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=OWNER.role))
        await seed.flush()
        task = await generated_task(seed, None)
        origin = await seed.get(Skill2EnvTaskOrigin, task.task_id)
        generation = await seed.get(Skill2EnvGeneration, origin.generation_id)
        job = await seed.get(JobSubmission, generation.job_id)
        job.status = RunStatus.RUNNING
        generation_id, job_id = generation.generation_id, job.job_id
        candidate = CandidateResult(
            variant=0,
            task_name=f"{task.org}/{task.name}",
            status="retained",
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest="sha256:" + "c" * 64,
            evidence_digest=origin.evidence_digest,
        )
        await seed.commit()
    async with factory() as worker, factory() as cancelling, factory() as observer:
        stale = await cancelling.get(JobSubmission, job_id)
        assert stale.status is RunStatus.RUNNING
        await worker.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .with_for_update()
        )
        job = await worker.get(JobSubmission, job_id)
        job.status = RunStatus.SUCCEEDED
        generation = await worker.get(Skill2EnvGeneration, generation_id)
        generation.stage = "completed"
        generation.candidates = [candidate.model_dump(mode="json")]
        generation.updated_at = datetime.now(UTC)
        completed_at = generation.updated_at
        await worker.flush()
        holder = await worker.scalar(sa.text("SELECT pg_backend_pid()"))
        waiter = await cancelling.scalar(sa.text("SELECT pg_backend_pid()"))
        pending = asyncio.create_task(
            routes.cancel_generation(generation_id, OWNER, cancelling)
        )
        try:
            await blocked(observer, waiter, holder)
            stale_generation = await cancelling.get(Skill2EnvGeneration, generation_id)
            assert stale_generation.stage == "queued"
            assert stale_generation.candidates == []
            await worker.commit()
            response = await asyncio.wait_for(pending, 5)
            assert response.status is RunStatus.SUCCEEDED
            assert response.stage == "completed"
            assert response.candidates == [candidate]
            assert response.updated_at == completed_at
            await cancelling.commit()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await worker.rollback()
    async with factory() as check:
        assert (await check.get(JobSubmission, job_id)).cancel_requested_at is None


def enable(api_app, tmp_path, *, sidecar=PIN):
    """Set supported local isolation and the existing immutable sidecar reference."""
    settings = api_app.state.services.settings
    api_app.state.services = replace(
        api_app.state.services,
        settings=settings.model_copy(
            update={
                "data_dir": tmp_path,
                "environment_name": "local",
                "storage": StorageSettings(backend="local"),
                "gcpbatch": settings.gcpbatch.model_copy(
                    update={"egress_sidecar_image": sidecar}
                ),
                "skill2env": Skill2EnvSettings(
                    enabled=True,
                    backend="docker",
                    codex_image="sha256:" + "a" * 64,
                    isolation_policy_version="1",
                ),
            }
        ),
    )


@pytest.mark.parametrize("route", ["github", "skillhub"])
@pytest.mark.parametrize("failure", [403, 429, 503, "network"])
async def test_source_transient_failures_are_retryable(
    client, api_app, users, tmp_path, monkeypatch, route, failure
):
    """Real source readers preserve upstream failure types across the HTTP boundary."""
    from ge_core.plugins.skill2env import sources

    enable(api_app, tmp_path)
    original = httpx.AsyncClient
    calls = []

    def upstream_response(request):
        """Model rate limits, server errors and transport loss without networking."""
        calls.append(request)
        if failure == "network":
            raise httpx.ConnectError("upstream unavailable", request=request)
        return httpx.Response(failure, request=request)

    def transport(*args, **kwargs):
        """Keep the real streaming client while replacing its network transport."""
        return original(
            *args, **kwargs, transport=httpx.MockTransport(upstream_response)
        )

    monkeypatch.setattr(sources.httpx, "AsyncClient", transport)
    monkeypatch.setattr(sources, "_catalog_cache", None)
    body = (
        {"url": "https://github.com/demo/review"}
        if route == "github"
        else {"path": "SkillHub/skills/demo"}
    )
    response = await client.post(
        "/skill2env/sources/" + route, headers=as_user(OWNER.user_id), json=body
    )
    assert response.status_code == 503, response.text
    assert calls


@pytest.mark.parametrize("route", ["github", "skillhub"])
async def test_malformed_sources_remain_422(client, api_app, users, tmp_path, route):
    """Malformed source input keeps its permanent validation response."""
    enable(api_app, tmp_path)
    body = {"url": "https://evil.invalid/skill"} if route == "github" else {"path": ""}
    response = await client.post(
        "/skill2env/sources/" + route, headers=as_user(OWNER.user_id), json=body
    )
    assert response.status_code == 422, response.text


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


@pytest.mark.parametrize(
    "sidecar,expected",
    [(PIN, True), (None, False), ("registry.example/egress:latest", False)],
)
async def test_task_tool_availability_includes_sidecar_readiness(
    client, api_app, users, tmp_path, sidecar, expected
):
    """The Tasks API exposes a tool only with immutable sidecar readiness."""
    enable(api_app, tmp_path, sidecar=sidecar)
    response = await client.get("/skill2env/config", headers=as_user(OWNER.user_id))
    assert response.status_code == 200
    assert response.json()["enabled"] is expected


async def test_blob_download_failure_retains_retryable_response(
    client, api_app, users, tmp_path, monkeypatch
):
    """Concurrent blob download errors retain their type through TaskGroup handling."""
    from ge_core.plugins.skill2env import sources

    enable(api_app, tmp_path)
    original = httpx.AsyncClient
    calls = []

    def upstream_response(request):
        """Resolve real inventory before failing the selected file download."""
        calls.append(str(request.url))
        if "/commits/" in request.url.path:
            return httpx.Response(200, json={"sha": "a" * 40})
        if "/git/trees/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {
                            "path": "SKILL.md",
                            "type": "blob",
                            "mode": "100644",
                            "size": 40,
                        }
                    ]
                },
            )
        return httpx.Response(503)

    def transport(*args, **kwargs):
        """Replace only networking on the actual streaming HTTP client."""
        return original(
            *args, **kwargs, transport=httpx.MockTransport(upstream_response)
        )

    monkeypatch.setattr(sources.httpx, "AsyncClient", transport)
    response = await client.post(
        "/skill2env/sources/github",
        headers=as_user(OWNER.user_id),
        json={"url": "https://github.com/demo/review"},
    )
    assert response.status_code == 503, response.text
    assert any("raw.githubusercontent.com" in url for url in calls)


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


@pytest.mark.parametrize("sidecar", [None, "registry.example/egress:latest"])
async def test_missing_sidecar_blocks_generation_and_revalidation(
    client, session, api_app, users, tmp_path, sidecar
):
    """Admission refuses unavailable isolation before reading creator credentials."""
    from ge_api.services.skill2env import Skill2EnvRefused, submit_generation
    from ge_core.plugins.skill2env.contracts import GenerationOptions

    enable(api_app, tmp_path, sidecar=sidecar)
    task = await generated_task(session, users)
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    generation = await session.get(Skill2EnvGeneration, origin.generation_id)
    with pytest.raises(Skill2EnvRefused, match="not ready"):
        await submit_generation(
            session,
            settings=api_app.state.services.settings,
            catalogs=None,
            secrets=None,
            owner_id=OWNER.user_id,
            source_id=generation.source_id,
            credential_id=uuid4(),
            options=GenerationOptions(),
            idempotency_key=uuid4().hex,
        )
    response = await client.post(
        f"/skill2env/tasks/{task.task_id}/revalidate", headers=as_user(OWNER.user_id)
    )
    assert response.status_code == 409, response.text
