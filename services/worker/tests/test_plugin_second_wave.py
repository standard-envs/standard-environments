"""Independent sessions exercise creation cancellation and kind-only admission."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_durability import FakeRunner, make_service
from test_skill2env_worker_feedback import case as cancellation_case
from test_skill2env_worker_feedback import job_row

from ge_api.db.tables import JobCredential, JobSubmission, UserCredential
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import RunnerEnvironment
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.plugins.skill2env.plugin import PLUGIN
from ge_core.ports.runner import RunStatus, RuntimeState
from ge_worker.runner_policy import preparation_identity
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy, synthetic_runner_request

case = cancellation_case


@pytest.mark.parametrize("runtime", [RuntimeState.ACTIVE, RuntimeState.INACTIVE])
async def test_cancel_cannot_wait_on_its_own_job_lock(case, runtime):
    """Both running and already-stopped runtimes can complete cancellation."""
    async with case.factory() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .values(cancel_requested_at=datetime.now(UTC))
        )
        await session.commit()
    case.runner.runtime_state = AsyncMock(return_value=runtime)
    case.runner.status_value = (
        RunStatus.FAILED if runtime is RuntimeState.INACTIVE else RunStatus.RUNNING
    )
    await asyncio.wait_for(case.service.cancel(case.job_id, "old-owner"), timeout=2)
    await asyncio.wait_for(case.service.terminalize(case.job_id, "old-owner"), 2)
    row = await job_row(case)
    assert row.status is (
        RunStatus.FAILED if runtime is RuntimeState.INACTIVE else RunStatus.CANCELLED
    )
    assert row.attempts == 1 and case.runner.submissions == []


@pytest.mark.parametrize("ready", [True, False])
@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("capacity", [True, False])
async def test_kind_only_remote_admission_does_not_claim_other_kinds(
    case, monkeypatch, ready, allowed, capacity
):
    """A ready kind owns its remote lane without granting that lane to Harbor."""
    plugin = replace(PLUGIN, environment_resolver=lambda settings: "gcpbatch")
    monkeypatch.setattr("ge_worker.service.task_creation_plugins", lambda: (plugin,))
    monkeypatch.setattr(
        "ge_core.plugins.registry.task_creation_plugins", lambda: (plugin,)
    )
    runner = FakeRunner()
    runner.ensure_ready = AsyncMock(side_effect=None if ready else OSError("not ready"))
    async with case.factory() as session:
        jobs = [
            JobSubmission(
                kind=kind,
                environment=environment,
                status=RunStatus.PENDING,
                submitted_by="dev-contributor",
                harbor_job_config={},
                workflow_run_id=str(uuid4()),
                wait_reason="capacity",
                max_attempts=1,
            )
            for kind, environment in [
                (GENERATION_KIND, "gcpbatch"),
                ("harbor_run", "gcpbatch"),
                (GENERATION_KIND, "docker"),
            ]
        ]
        session.add_all(jobs)
        await session.commit()
        service = make_service(
            session,
            FakeRunner(),
            WorkerSettings(
                kinds=[GENERATION_KIND, "harbor_run"],
                max_running_jobs=8,
                max_concurrent_vms=8 if capacity else 1,
            ),
        )
        service._sessionmaker = case.factory
        request = synthetic_runner_request()
        reference = runner.runner_image_reference
        await select_runner_policy(session, service.deployment, request, reference)
        for job in jobs[:2]:
            job.runner_image_workflow_id = preparation_identity(
                request.workflow_id, reference
            )
            job.runner_image_digest = "registry.test/ge/runner@sha256:" + "a" * 64
        await session.commit()
        configured = service._services.settings.model_copy(
            update={
                "runner": service._services.settings.runner.model_copy(
                    update={
                        "allowed_lanes": frozenset(
                            [RunnerEnvironment.DOCKER, RunnerEnvironment.GCPBATCH]
                            if allowed
                            else [RunnerEnvironment.DOCKER]
                        )
                    }
                )
            }
        )
        service._services = replace(
            service._services,
            settings=configured,
            kind_runners={GENERATION_KIND: runner},
            runners={},
        )
    admitted = await service.admit()
    assert set(admitted) == (
        {jobs[0].job_id} if ready and allowed and capacity else set()
    )
    async with case.factory() as session:
        for job in jobs[1:]:
            current = await session.get(JobSubmission, job.job_id)
            assert current.status is RunStatus.PENDING and current.attempts == 0


async def test_recovery_adopts_handle_without_relocking_a_second_session(case):
    """A lost handle checkpoint recovers the existing run without another launch."""
    durable = case.runner.handle()
    async with case.factory() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .values(external_ref=None)
        )
        await session.commit()
    case.runner.read_handle = lambda job_id: durable
    await asyncio.wait_for(case.service.recover_launch(case.job_id, "old-owner"), 2)
    row = await job_row(case)
    assert row.external_ref == durable.external_ref
    assert row.status is RunStatus.RUNNING and row.attempts == 1
    assert case.runner.submissions == []


@pytest.mark.parametrize("runtime", [RuntimeState.ACTIVE, RuntimeState.INACTIVE])
async def test_cancel_rotation_is_durable_before_native_channel_disposal(
    case, tmp_path, runtime
):
    """The lifecycle may commit rotation while cancellation borrows its session."""
    original = json.dumps(
        {
            "tokens": {
                "account_id": "fake-account",
                "access_token": "fake-original-access-Q72hfPn",
                "refresh_token": "fake-original-refresh-R91kdTs",
            }
        }
    )
    rotated = json.dumps(
        {
            "tokens": {
                "account_id": "fake-account",
                "access_token": "fake-rotated-access-C56whGj",
                "refresh_token": "fake-rotated-refresh-M38vfLy",
            }
        }
    )
    vault = LocalFileSecretStore(tmp_path / "fake-native-vault")
    initial_ref = await vault.put(original)
    credential = UserCredential(
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="fake-native-login",
        secret_ref=initial_ref,
        fingerprint=uuid4().hex,
        hint="fake-auth.json",
    )
    async with case.factory() as session:
        session.add(credential)
        await session.flush()
        session.add(
            JobCredential(
                job_id=case.job_id,
                role=CredentialRole.AGENT,
                credential_id=credential.credential_id,
            )
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == case.job_id)
            .values(cancel_requested_at=datetime.now(UTC))
        )
        await session.commit()
    case.service._services = replace(case.service._services, secrets=vault)
    case.runner.rotation = (original, rotated)
    case.runner.runtime_state = AsyncMock(return_value=runtime)
    case.runner.status_value = (
        RunStatus.FAILED if runtime is RuntimeState.INACTIVE else RunStatus.RUNNING
    )
    release = case.runner.release_auth_rotation
    observed = []

    async def release_after_commit(job_id):
        """Read rotation through an independent connection before channel removal."""
        async with case.factory() as session:
            current = await session.get(UserCredential, credential.credential_id)
            assert current.secret_ref != initial_ref
            assert await vault.get(current.secret_ref) == rotated
        observed.append(job_id)
        await release(job_id)

    case.runner.release_auth_rotation = release_after_commit
    await asyncio.wait_for(case.service.cancel(case.job_id, "old-owner"), 3)
    await asyncio.wait_for(case.service.terminalize(case.job_id, "old-owner"), 3)
    row = await job_row(case)
    assert observed and observed[0] == case.job_id
    assert case.runner.discarded == [case.job_id]
    assert row.status is (
        RunStatus.FAILED if runtime is RuntimeState.INACTIVE else RunStatus.CANCELLED
    )
    assert row.attempts == 1 and case.runner.submissions == []
