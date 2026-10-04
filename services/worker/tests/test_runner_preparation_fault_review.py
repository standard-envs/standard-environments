"""Worker preparation frees activity slots and persists exact unstarted state."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest, RunnerPreparationFailed
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy

pytest_plugins = ["test_worker_runner_preparation"]


async def test_queued_probe_releases_all_activity_callers_before_io(preparation):
    """A blocked registry read leaves one watcher and no blocked preparation calls."""
    service, _, runner, _, _, _ = preparation
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(reference=None):
        """Retain one real asynchronous read until all queued calls have returned."""
        entered.set()
        await release.wait()
        return [], "registry.test/ge/runner@sha256:" + "c" * 64

    runner.inspect_runner_image = blocked
    calls = [
        asyncio.create_task(service._runner_image_reasons(runner, queued=True))
        for _ in range(1000)
    ]
    await entered.wait()
    try:
        done, pending = await asyncio.wait(calls, timeout=0.2)
        assert len(done) == 1000 and not pending
        assert len(service._runner_probe_tasks) == 1
        assert all("probe_failed" in task.result()[0][0] for task in done)
        release.set()
        await asyncio.gather(*service._runner_probe_tasks.values())
        reasons, digest = await service._runner_image_reasons(runner, queued=True)
        assert reasons == [] and digest.endswith("c" * 64)
    finally:
        release.set()
        await asyncio.gather(*calls, return_exceptions=True)


async def test_close_cancels_probe_before_closing_runner(preparation):
    """Shutdown retrieves the registry watcher's cancellation before transport close."""
    service, _, runner, _, _, _ = preparation
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def blocked(reference=None):
        """Record cancellation instead of accessing the transport after close."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def close_runner():
        """Require the shared watcher's teardown to precede transport teardown."""
        assert stopped.is_set()

    runner.inspect_runner_image = blocked
    runner.close = close_runner
    service._services = SimpleNamespace(
        runner=runner, runners={"gcpbatch": runner}, secrets=SimpleNamespace()
    )
    service._studio_load_jobs = {}
    service._bundle_sweep_later = None
    caller = asyncio.create_task(service._runner_image_reasons(runner, queued=True))
    await entered.wait()
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    try:
        await service.close()
        assert service._runner_probe_tasks == {}
    finally:
        tasks = list(service._runner_probe_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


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
        assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_started_at == original
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()


@pytest.mark.parametrize("attempt", [1, 3])
@pytest.mark.parametrize("refusal", ["image", "configuration"])
async def test_permanent_launch_image_refusal_restores_charged_attempt(
    session, monkeypatch, attempt, refusal
):
    """Permanent image or publication configuration refusal refunds launch attempts."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    digest = request.repository + "@sha256:" + "c" * 64

    configuration_error = RunnerPublicationConfigurationError(
        "runner publication configuration: public key must be Ed25519 PEM"
    )

    class RefusingRunner(FakeRunner):
        """Expose permanent refusal before request construction or image launch."""

        def runner_image_request(self, provider):
            """Refuse broken publication trust or return the retained image identity."""
            if refusal == "configuration":
                raise configuration_error
            return request

        async def inspect_runner_image(self, reference=None):
            """Refuse the exact launch image before any provider submission."""
            assert reference == digest
            return ["runner_image_behind_contract: permanent"], None

    runner = RefusingRunner()
    service = make_service(session, runner, WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": runner})
    await select_runner_policy(
        session, service.deployment, request, runner.runner_image_reference
    )
    monkeypatch.setattr(service, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(service, "_placement_observer", lambda *_: None)
    row = await store.enqueue(
        session, harbor_job_config={"agents": [{"name": "nop"}]}, environment="gcpbatch"
    )
    row.status = RunStatus.RUNNING
    row.workflow_run_id = "owner"
    row.attempts = attempt
    row.max_attempts = 3
    row.runner_image_workflow_id = preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    row.runner_image_digest = digest
    await session.commit()
    await service.claim_and_launch(session, claimed_job=row, run_id="owner")
    await session.commit()
    await session.refresh(row)
    assert row.status is RunStatus.FAILED
    assert row.attempts == attempt - 1
    assert row.failure_reason == "runner_image_preparation_failed"
    assert row.failure_retryable is False
    assert row.external_ref is None and not runner.submissions
    if refusal == "configuration":
        assert row.last_error == str(configuration_error)
        with pytest.raises(RunnerPreparationFailed) as failure:
            await service._prepared_launch_runner(row, session)
        assert str(failure.value) == str(configuration_error)
        assert failure.value.__cause__ is configuration_error


@pytest.mark.parametrize("lose_owner", [False, True])
async def test_build_run_persisted_and_owner_fenced_before_result_io(
    session, preparation, lose_owner
):
    """Recovery sees the committed build run before polling; stale owners write none."""
    service, _, runner, client, _, request = preparation
    from ge_core.runner_images import RunnerPreparationFailed

    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.workflow_run_id = "owner"
    row.wait_reason = "runner_image"
    row.runner_image_workflow_id = preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    row.runner_image_started_at = datetime.now(UTC) - timedelta(minutes=4)
    original = row.runner_image_started_at
    await session.commit()
    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    service._relock_owned = JobService._relock_owned.__get__(service)
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "runner_image_behind_contract: old"
    real_start = client.start_runner_image

    async def start(authorized):
        """Change workflow ownership while the provider start is in flight."""
        started = await real_start(authorized)
        if lose_owner:
            async with maker() as other:
                await other.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == row.job_id)
                    .values(workflow_run_id="new-owner")
                )
                await other.commit()
        return started

    async def result(workflow_id, run_id):
        """Observe only committed state through an independent recovery session."""
        async with maker() as other:
            persisted = await other.get(JobSubmission, row.job_id)
            assert persisted is not None
            assert persisted.runner_image_run_id == run_id == "new-run"
            assert persisted.runner_image_workflow_id == preparation_identity(
                request.workflow_id, runner.runner_image_reference
            )
            assert workflow_id == request.workflow_id
            assert persisted.runner_image_started_at == original
        raise RunnerPreparationFailed("stop after durable run observation")

    client.start_runner_image = start
    client.runner_image_result.side_effect = result
    if lose_owner:
        with pytest.raises(store.StaleRun):
            await service._prepare_runner_image(session, row)
        client.runner_image_result.assert_not_awaited()
        async with maker() as other:
            persisted = await other.get(JobSubmission, row.job_id)
            assert persisted is not None
            assert persisted.workflow_run_id == "new-owner"
            assert persisted.runner_image_run_id is None
    else:
        assert await service._prepare_runner_image(session, row) == 10
        client.runner_image_result.assert_not_awaited()
        with pytest.raises(RunnerPreparationFailed, match="durable run observation"):
            await service._prepare_runner_image(session, row)


@pytest.mark.parametrize("attempt", [1, 3])
@pytest.mark.parametrize("minutes", [44, 46])
@pytest.mark.parametrize("mixed", [False, True])
async def test_missing_final_launch_digest_preserves_owned_preparation_hold(
    session, monkeypatch, attempt, minutes, mixed
):
    """Missing exact digests restore attempts; permanent mixed reasons still fail."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    digest = request.repository + "@sha256:" + "c" * 64

    class MissingRunner(FakeRunner):
        """Return the production missing-digest reason with its operator guidance."""

        def runner_image_request(self, provider):
            """Retain the already completed durable image preparation identity."""
            return request

        async def inspect_runner_image(self, reference=None):
            """Report an absent exact digest with optional permanent incompatibility."""
            assert reference == digest
            reasons = [
                f"runner_image_missing: {digest}; "
                "repoint GE_GCPBATCH__RUNNER_IMAGE at a readable digest"
            ]
            if mixed:
                reasons.append("runner_image_behind_contract: permanent")
            return reasons, None

    runner = MissingRunner()
    service = make_service(session, runner, WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": runner})
    await select_runner_policy(
        session, service.deployment, request, runner.runner_image_reference
    )
    monkeypatch.setattr(service, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(service, "_placement_observer", lambda *_: None)
    row = await store.enqueue(
        session,
        harbor_job_config={"agents": [{"name": "nop"}]},
        environment="gcpbatch",
    )
    row.status = RunStatus.RUNNING
    row.workflow_run_id = "owner"
    row.attempts = attempt
    row.max_attempts = 3
    row.runner_image_workflow_id = preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    row.runner_image_run_id = "exact"
    row.runner_image_digest = digest
    clock = [datetime.now(UTC)]

    class Clock(datetime):
        """Advance wall time without changing the durable hold's original timestamp."""

        @classmethod
        def now(cls, tz=None):
            """Return the controlled UTC instant used by launch and preparation."""
            return clock[0]

    monkeypatch.setattr("ge_worker.service.datetime", Clock)
    await session.commit()
    await service.claim_and_launch(session, claimed_job=row, run_id="owner")
    await session.commit()
    await session.refresh(row)
    assert row.attempts == attempt - 1
    assert row.runner_image_digest == digest and row.runner_image_run_id == "exact"
    assert row.workflow_run_id == "owner"
    assert row.external_ref is None and not runner.submissions
    if mixed:
        assert row.runner_image_started_at is None
        assert row.status is RunStatus.FAILED
        assert row.failure_reason == "runner_image_preparation_failed"
        assert row.failure_retryable is False
    else:
        assert row.status is RunStatus.PENDING
        assert row.wait_reason == "runner_image"
        original = row.runner_image_started_at
        assert original == clock[0]
        clock[0] += timedelta(minutes=minutes)
        if minutes == 46:
            assert await service._check_runner_image(session, row) is None
            await session.commit()
            await session.refresh(row)
            assert row.status is RunStatus.FAILED
            assert row.failure_reason == "runner_image_preparation_failed"
            assert row.failure_retryable is False
            assert "exceeded 45 minutes" in row.last_error
            assert row.attempts == attempt - 1
            assert row.runner_image_started_at == original
        else:
            assert await service._check_runner_image(session, row) == 10
            assert row.status is RunStatus.PENDING
            assert row.attempts == attempt - 1
            assert row.runner_image_started_at == original


async def test_unrelated_launch_request_error_keeps_its_type(preparation):
    """Only publication configuration errors become permanent preparation failures."""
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
