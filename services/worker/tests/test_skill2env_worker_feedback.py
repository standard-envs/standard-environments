"""Worker plugin regressions exercise production retry bounds and ownership fences."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from google.auth.exceptions import TransportError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner, make_service
from test_skill2env_worker import ConversionRunner, conversion, service_for

from ge_api.db.tables import JobCredential, JobSubmission, User, UserCredential
from ge_api.db.tables.skill2env import Skill2EnvGeneration
from ge_api.services.credentials import RefreshSweep
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.plugins.skill2env.plugin import PLUGIN
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


@pytest.fixture
async def case(isolated_engine):
    """Commit a production one-attempt conversion with real independent sessions."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await session.commit()
        job, generation = await conversion(session)
        runner = ConversionRunner(job.job_id)
        job.max_attempts = 1
        job.attempts = 1
        job.workflow_run_id = "old-owner"
        job.external_ref = runner.handle().external_ref
        await session.commit()
        service = JobService(
            factory,
            service_for(session, runner)._services,
            WorkerSettings(max_attempts=3),
        )
        return SimpleNamespace(
            factory=factory,
            service=service,
            runner=runner,
            job_id=job.job_id,
            generation_id=generation.generation_id,
        )


async def terminal_marker(case, status):
    """Persist completed runtime proof without reopening the launch reservation."""
    async with case.factory() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .values(terminal_status=status)
        )
        await session.commit()


async def job_row(case):
    """Read durable worker state through a fresh connection."""
    async with case.factory() as session:
        return await session.get(JobSubmission, case.job_id)


async def test_one_launch_import_retries_after_restart(case, monkeypatch):
    """A transient import retries completed evidence without another paid launch."""
    await terminal_marker(case, RunStatus.SUCCEEDED)
    importer = AsyncMock(side_effect=[OSError("temporary CAS outage"), None])
    monkeypatch.setattr("ge_api.services.skill2env.complete_generation", importer)
    await case.service.terminalize(case.job_id, "old-owner")
    row = await job_row(case)
    assert row.status == RunStatus.RUNNING and row.terminalization_attempts == 1
    assert row.attempts == row.max_attempts == 1
    assert case.runner.discarded == []
    restarted = JobService(case.factory, case.service._services, case.service._settings)
    await restarted.terminalize(case.job_id, "old-owner")
    assert (await job_row(case)).status == RunStatus.SUCCEEDED
    assert importer.await_count == 2 and len(case.runner.collected) == 2
    assert case.runner.submissions == [] and case.runner.discarded == [case.job_id]


async def test_import_exhaustion_uses_worker_bound(case, monkeypatch):
    """Independent result retries still stop at the configured worker bound."""
    await terminal_marker(case, RunStatus.SUCCEEDED)
    importer = AsyncMock(side_effect=OSError("persistent import outage"))
    monkeypatch.setattr("ge_api.services.skill2env.complete_generation", importer)
    for attempt in range(1, case.service._settings.max_attempts + 1):
        await case.service.terminalize(case.job_id, "old-owner")
        row = await job_row(case)
        assert row.terminalization_attempts == attempt
        assert row.status == (RunStatus.FAILED if attempt == 3 else RunStatus.RUNNING)
    assert importer.await_count == 3 and case.runner.submissions == []
    assert row.attempts == row.max_attempts == 1


@pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.CANCELLED])
async def test_one_launch_cleanup_can_retry(case, status):
    """Plugin cleanup gates use the terminal bound rather than paid launch attempts."""
    await terminal_marker(case, status)
    cleanup = [False, True]

    def discard(job_id):
        """Delay private-state disposal once without launching another runtime."""
        case.runner.discarded.append(job_id)
        return EvidenceCleanupResult(complete=cleanup.pop(0), progressed=False)

    case.runner.discard_secrets = discard
    await case.service.terminalize(case.job_id, "old-owner")
    assert (await job_row(case)).status == RunStatus.RUNNING
    await case.service.terminalize(case.job_id, "old-owner")
    assert (await job_row(case)).status == status
    assert case.runner.submissions == []


async def test_pending_native_login_remains_in_refresh_sweep(
    session, users, monkeypatch
):
    """Queued native jobs have not taken over refresh from the central vault."""
    credential = UserCredential(
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="Codex",
        secret_ref="mock-vault-ref",
        fingerprint=uuid4().hex,
        hint="auth.json",
    )
    session.add(credential)
    await session.flush()
    job, _ = await conversion(
        session,
        credentials=[
            JobCredential(
                role=CredentialRole.AGENT, credential_id=credential.credential_id
            )
        ],
    )
    job.status = RunStatus.PENDING
    job.attempts = 0
    await session.flush()
    refresh = AsyncMock(return_value=RefreshSweep(0, 0, 0, 0, (), ()))
    monkeypatch.setattr(
        "ge_worker.service.refresh_expiring_subscription_credentials", refresh
    )
    await service_for(
        session, ConversionRunner(job.job_id)
    )._refresh_expiring_credentials(session)
    assert credential.credential_id not in refresh.await_args.kwargs["exclude"]


@pytest.mark.parametrize("missing_result", [False, True])
async def test_failed_plugin_classification_is_durable_before_cleanup(
    case, monkeypatch, missing_result
):
    """Failure metadata commits before irreversible private-state cleanup starts."""
    current = case.runner.handle(RunStatus.FAILED).model_copy(
        update={
            "failure_stage": "agent",
            "failure_reason": "skill2env_runtime_failure",
            "failure_retryable": True,
        }
    )
    if missing_result:
        case.runner.collect_error = FileNotFoundError("no conversion receipt")
    seen = []

    async def cleanup(job):
        """Observe committed classification on a separate PostgreSQL connection."""
        row = await job_row(case)
        seen.append((row.failure_stage, row.failure_reason, row.failure_retryable))
        return EvidenceCleanupResult(complete=True, progressed=False)

    monkeypatch.setattr(case.service, "_discard_run_secrets", cleanup)
    async with case.factory() as session:
        job = await session.get(JobSubmission, case.job_id)
        outcome = await case.service._finish_terminal(
            session, job, case.runner.handle(), current
        )
        await session.commit()
    assert outcome.status == RunStatus.FAILED
    assert seen == [("agent", "skill2env_runtime_failure", False)]
    row = await job_row(case)
    assert (
        row.failure_reason == "skill2env_runtime_failure"
        and row.failure_retryable is False
    )


@pytest.mark.parametrize(
    "failure", ["missing", "value", "os", "hosted", "runtime", "transport", "cancel"]
)
@pytest.mark.parametrize("ordinary_unready", [False, True])
async def test_unready_kind_stays_pending_other_ready_work_is_admitted(
    case, monkeypatch, caplog, failure, ordinary_unready
):
    """Kind readiness failures leave attempts untouched while other kinds advance."""
    ready_kind = "ready_creation_tool"
    local_plugin = replace(PLUGIN, environment_resolver=lambda settings: "docker")
    other_plugin = replace(local_plugin, plugin_id="ready", job_kind=ready_kind)
    monkeypatch.setattr(
        "ge_worker.service.task_creation_plugins", lambda: (local_plugin, other_plugin)
    )
    monkeypatch.setattr(
        "ge_core.plugins.registry.task_creation_plugins",
        lambda: (local_plugin, other_plugin),
    )
    settings = WorkerSettings(
        kinds=[GENERATION_KIND, ready_kind, "harbor_run", "image_build"],
        max_running_jobs=8,
        max_launches_per_tick=8,
    )
    async with case.factory() as session:
        jobs = []
        for kind in settings.kinds:
            job = JobSubmission(
                kind=kind,
                submitted_by="dev-contributor",
                environment="docker",
                status=RunStatus.PENDING,
                harbor_job_config={},
                max_attempts=1,
                workflow_run_id=str(uuid4()),
                wait_reason="capacity",
            )
            session.add(job)
            jobs.append(job)
        await session.commit()
        service = make_service(session, FakeRunner(), settings)
        service._sessionmaker = case.factory
    if ordinary_unready:
        service._services.runner.ensure_ready = AsyncMock(
            side_effect=OSError("docker unavailable")
        )
    ready_runner = FakeRunner()
    ready_runner.ensure_ready = AsyncMock()
    bad_runner = FakeRunner()
    if failure == "hosted":
        from ge_core.plugins.skill2env.gcp_runner import Skill2EnvGcpRunner

        clients = AsyncMock()
        bad_runner = Skill2EnvGcpRunner(service._services.settings, clients)
    else:
        faults = {
            "value": ValueError,
            "runtime": RuntimeError,
            "transport": TransportError,
            "cancel": asyncio.CancelledError,
        }
        fake_secret = "fake-readiness-refresh-Q72hfPn"
        detail = '{"refresh_token": "' + fake_secret + '"}' + "x" * 400
        bad_runner.ensure_ready = AsyncMock(
            side_effect=faults.get(failure, OSError)(detail)
        )
    service._services = replace(
        service._services,
        kind_runners={
            **({GENERATION_KIND: bad_runner} if failure != "missing" else {}),
            ready_kind: ready_runner,
        },
    )
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await service.admit()
        async with case.factory() as session:
            for job in jobs:
                current = await session.get(JobSubmission, job.job_id)
                assert current.status is RunStatus.PENDING and current.attempts == 0
        ready_runner.ensure_ready.assert_not_awaited()
        return
    admitted = await service.admit()
    if failure in {"runtime", "transport"}:
        warning = next(
            r.getMessage()
            for r in caplog.records
            if "creation runner" in r.getMessage()
        )
        assert (
            fake_secret not in warning
            and len(warning.split(" unavailable: ", 1)[1]) <= 300
        )
        assert faults[failure].__name__ in warning
    expected = [jobs[1], jobs[3]] if ordinary_unready else jobs[1:]
    assert set(admitted) == {job.job_id for job in expected}
    async with case.factory() as session:
        unavailable = await session.get(JobSubmission, jobs[0].job_id)
        assert unavailable.status == RunStatus.PENDING and unavailable.attempts == 0
        assert unavailable.max_attempts == 1
    ready_runner.ensure_ready.assert_awaited_once()
    if failure == "hosted":
        clients.assert_not_awaited()


async def test_reconciliation_uses_resolved_environment_and_kind(
    session, users, monkeypatch
):
    """Plugin reconciliation keeps every deployment's own-kind lane records."""
    plugin = replace(PLUGIN, environment_resolver=lambda settings: "ec2")
    monkeypatch.setattr("ge_worker.service.task_creation_plugins", lambda: (plugin,))
    jobs = []
    for environment, kind, status, deployment in [
        ("ec2", GENERATION_KIND, RunStatus.RUNNING, "another-deployment"),
        ("ec2", GENERATION_KIND, RunStatus.FAILED, "default"),
        ("gcpbatch", GENERATION_KIND, RunStatus.RUNNING, "default"),
        ("ec2", "harbor_run", RunStatus.RUNNING, "default"),
    ]:
        job = JobSubmission(
            environment=environment,
            kind=kind,
            status=status,
            deployment=deployment,
            submitted_by="dev-contributor",
            harbor_job_config={},
        )
        session.add(job)
        jobs.append(job)
    await session.flush()
    runner = FakeRunner()
    runner.reconcile = AsyncMock(
        return_value=SimpleNamespace(deleted_jobs=[], deleted_secrets=[])
    )
    service = service_for(session, runner)
    await service._maybe_reconcile_remote_lanes(session)
    active, known = runner.reconcile.await_args.args
    assert active == [jobs[0].job_id] and set(known) == {jobs[0].job_id, jobs[1].job_id}


async def test_unknown_kind_runner_never_reconciles_foreign_estate(session, users):
    """Unknown purpose runners cannot infer a deletion estate from a fallback lane."""
    runner = FakeRunner()
    runner.reconcile = AsyncMock(
        return_value=SimpleNamespace(deleted_jobs=[], deleted_secrets=[])
    )
    service = make_service(session, FakeRunner(), WorkerSettings())
    service._services = replace(
        service._services, kind_runners={"unregistered_tool": runner}
    )
    await service._maybe_reconcile_remote_lanes(session)
    runner.reconcile.assert_not_awaited()


async def test_stale_poll_cannot_regress_new_owner_phase(case):
    """An actual lease transfer during status invalidates the old checkpoint session."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_status(handle):
        """Return old generation progress after the replacement owner has advanced."""
        entered.set()
        await release.wait()
        case.runner.state = case.runner.state.model_copy(update={"phase": "generation"})
        return case.runner.handle()

    case.runner.status = delayed_status
    polling = asyncio.create_task(case.service.poll_once(case.job_id, "old-owner"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with case.factory() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == case.job_id)
                .values(workflow_run_id="new-owner")
            )
            await session.execute(
                sa.update(Skill2EnvGeneration)
                .where(Skill2EnvGeneration.job_id == case.job_id)
                .values(stage="validation")
            )
            await session.commit()
        release.set()
        with suppress(store.StaleRun):
            await asyncio.wait_for(polling, 5)
    finally:
        release.set()
        if not polling.done():
            polling.cancel()
        await asyncio.wait_for(asyncio.gather(polling, return_exceptions=True), 5)
    async with case.factory() as session:
        generation = await session.get(Skill2EnvGeneration, case.generation_id)
        assert generation.stage == "validation"
        assert (
            await session.get(JobSubmission, case.job_id)
        ).workflow_run_id == "new-owner"


async def test_stale_native_reconciliation_never_invokes_lifecycle(case, monkeypatch):
    """A cached old owner cannot publish credentials through an independent session."""
    publication = AsyncMock()
    monkeypatch.setattr(
        "ge_worker.service.lifecycle_for",
        lambda kind: SimpleNamespace(reconcile_credential=publication),
    )
    async with case.factory() as stale, case.factory() as replacement:
        job = await stale.get(JobSubmission, case.job_id)
        await replacement.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .values(workflow_run_id="new-owner")
        )
        await replacement.commit()
        with suppress(store.StaleRun):
            await case.service._reconcile_runner_credential(job, case.runner)
    publication.assert_not_awaited()
