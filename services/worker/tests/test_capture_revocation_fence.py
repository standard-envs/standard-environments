"""The launch capture's credential-free and revocation paths."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_job_submission import FakeRunner, make_service
from test_judge_launch_revocation import wait_until_blocked_or_done

from ge_api.db.tables import (
    JobCredential,
    JobGatewayRoute,
    JobSubmission,
    User,
    UserCredential,
)
from ge_api.services.credentials import lock_secret_registry, revoke_credential
from ge_api.services.job_log_redaction import JobLogRedactionUnavailable
from ge_core.models.credential import (
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.identity import Role
from ge_core.ports.runner import JobSpec, RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_worker import service as worker_service_module
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


class _Secrets:
    """A synthetic secret store for an isolated revocation."""

    async def delete(self, ref: str) -> None:
        """Discard the synthetic reference."""


async def _seed(factory, *, role: str | None = None):
    """Commit a submitter, job and optional injected credential."""
    user_id, job_id, credential_id = f"capture-{uuid4()}", uuid4(), uuid4()
    async with factory.begin() as session:
        session.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            JobSubmission(job_id=job_id, submitted_by=user_id, harbor_job_config={})
        )
        if role:
            session.add(
                UserCredential(
                    credential_id=credential_id,
                    user_id=user_id,
                    provider=CredentialProvider.HUGGINGFACE,
                    kind=CredentialKind.API_KEY,
                    label="capture",
                    secret_ref=f"file:{uuid4().hex}",
                    fingerprint=uuid4().hex,
                    hint="synthetic",
                )
            )
            if role != "task":
                session.add(
                    JobCredential(
                        job_id=job_id,
                        credential_id=credential_id,
                        role=CredentialRole(role),
                    )
                )
    return user_id, job_id, credential_id


@pytest.mark.parametrize("bound_role", [None, "agent"], ids=["unbound", "bound"])
async def test_empty_capture_does_not_wait_for_the_registry(
    isolated_engine, bundle_storage, tmp_path, bound_role: str | None
) -> None:
    """An empty spec marks its job, even when a credential is bound for later."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, job_id, _ = await _seed(factory, role=bound_role)
    async with factory() as holder, factory() as capture:
        await lock_secret_registry(holder)
        job = await capture.get(JobSubmission, job_id)
        await capture.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        service = make_service(
            capture, FakeRunner(), data_dir=tmp_path, storage=bundle_storage
        )
        await service._capture_log_redaction_context(
            capture, job, JobSpec(job_id=job_id, harbor_job_config={})
        )
        assert job.log_redaction_by_pattern


async def test_task_secret_material_without_ids_keeps_registry(
    isolated_engine, bundle_storage, tmp_path
) -> None:
    """An inconsistent task-secret capture must not take the empty path."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, job_id, _ = await _seed(factory)
    async with factory() as holder, factory() as capture:
        await lock_secret_registry(holder)
        job = await capture.get(JobSubmission, job_id)
        await capture.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        service = make_service(
            capture, FakeRunner(), data_dir=tmp_path, storage=bundle_storage
        )
        spec = JobSpec(
            job_id=job_id, harbor_job_config={}, task_secrets={"TOKEN": "synthetic"}
        )
        with pytest.raises(DBAPIError) as blocked:
            await service._capture_log_redaction_context(capture, job, spec)
        assert blocked.value.orig.sqlstate == "55P03"


@pytest.mark.parametrize(
    "field", ["litellm_key", "gateway_runtime", "judge_gateway_runtime"]
)
async def test_gateway_material_keeps_registry(
    isolated_engine, bundle_storage, tmp_path, field: str
) -> None:
    """Gateway keys are credentials even without saved-credential IDs."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, job_id, _ = await _seed(factory)
    async with factory() as holder, factory() as capture:
        await lock_secret_registry(holder)
        job = await capture.get(JobSubmission, job_id)
        await capture.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        service = make_service(
            capture, FakeRunner(), data_dir=tmp_path, storage=bundle_storage
        )
        value = (
            "synthetic"
            if field == "litellm_key"
            else GatewayRuntime(key="synthetic", base_url="https://example.test")
        )
        spec = JobSpec(job_id=job_id, harbor_job_config={}, **{field: value})
        with pytest.raises(DBAPIError) as blocked:
            await service._capture_log_redaction_context(capture, job, spec)
        assert blocked.value.orig.sqlstate == "55P03"


@pytest.mark.parametrize("role", ["agent", "judge", "task"])
async def test_capture_waits_for_an_inflight_revoke(
    isolated_engine, bundle_storage, tmp_path, role: str
) -> None:
    """An injected credential keeps the existing fence until the revoke commits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    user_id, job_id, credential_id = await _seed(factory, role=role)
    credential = CredentialMaterial(env={"TOKEN": "synthetic"})
    spec = JobSpec(
        job_id=job_id,
        harbor_job_config={},
        credential=credential if role == "agent" else None,
        judge_credential=credential if role == "judge" else None,
    )
    task_ids = {credential_id} if role == "task" else set()
    async with factory() as revoker, factory() as capture:
        await revoke_credential(
            revoker, _Secrets(), credential_id=credential_id, user_id=user_id
        )
        job = await capture.get(JobSubmission, job_id)
        await capture.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        service = make_service(
            capture, FakeRunner(), data_dir=tmp_path, storage=bundle_storage
        )
        with pytest.raises(DBAPIError) as blocked:
            await service._capture_log_redaction_context(capture, job, spec, task_ids)
        assert blocked.value.orig.sqlstate == "55P03"
        await capture.rollback()
        await revoker.commit()
        job = await capture.get(JobSubmission, job_id)
        with pytest.raises(JobLogRedactionUnavailable):
            await service._capture_log_redaction_context(capture, job, spec, task_ids)
        assert not job.log_redaction_by_pattern


async def test_capture_in_owned_session_locks_job_before_registry_against_revoke(
    isolated_engine: AsyncEngine,
    bundle_storage: ObjectStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no admission lock is held, `_capture_log_redaction_context` locks the job
    row before the registry so `_owned_session`'s commit fence cannot deadlock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        template = make_service(
            setup, FakeRunner(), data_dir=tmp_path, storage=bundle_storage
        )
    service = JobService(factory, template._services, WorkerSettings())
    user_id, job_id, credential_id = f"capture-{uuid4()}", uuid4(), uuid4()
    secret_ref = await service._services.secrets.put("synthetic")
    async with factory.begin() as seed:
        seed.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            UserCredential(
                credential_id=credential_id,
                user_id=user_id,
                provider=CredentialProvider.CHEAPERINFERENCE,
                kind=CredentialKind.API_KEY,
                label="capture-order",
                secret_ref=secret_ref,
                fingerprint=uuid4().hex,
                hint="synthetic",
            )
        )
        await seed.flush()
        seed.add(
            JobSubmission(
                job_id=job_id,
                submitted_by=user_id,
                status=RunStatus.RUNNING,
                workflow_run_id="capture-fence-run",
                log_redaction_by_pattern=True,
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.test",
                    key_alias=f"ge-job-{job_id}",
                    model="cheaperinference/gpt-4.1-nano",
                    secret_ref=f"vault:gateway:{job_id}",
                    funding_route="byo_api_key",
                    credential_id=credential_id,
                    credential_secret_ref=secret_ref,
                    provider=CredentialProvider.CHEAPERINFERENCE,
                    upstream_model="openai/gpt-4.1-nano",
                    deployment_alias=login_deployment_alias(
                        credential_id, "openai/gpt-4.1-nano"
                    ),
                    input_cost_per_token=0.000000085,
                    output_cost_per_token=0.00000034,
                    catalog_endpoint="https://api.cheaperinference.com/v1/models",
                    catalog_observed_at=datetime.now(UTC),
                ),
            )
        )
    capture_at_registry = asyncio.Event()
    resume_capture = asyncio.Event()
    capture_pid: list[int] = []
    real_refuse = worker_service_module.refuse_revoked_credentials

    async def pause_holding_registry(session: AsyncSession, ids: set[UUID]) -> None:
        """Hold inside capture after `lock_secret_registry` until revoke blocks."""
        pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        capture_pid.append(pid)
        capture_at_registry.set()
        await resume_capture.wait()
        await real_refuse(session, ids)

    monkeypatch.setattr(
        worker_service_module, "refuse_revoked_credentials", pause_holding_registry
    )
    spec = JobSpec(
        job_id=job_id,
        harbor_job_config={},
        gateway_runtime=GatewayRuntime(
            key="synthetic", base_url="https://example.test"
        ),
    )

    async def run_capture() -> None:
        """Run capture inside `_owned_session` so commit triggers its row-lock fence."""
        async with service._owned_session(job_id, "capture-fence-run") as capture:
            job = await capture.get_one(JobSubmission, job_id)
            await service._capture_log_redaction_context(capture, job, spec)
            await capture.commit()

    async def run_revoke() -> None:
        """Revoke the active gateway route's login without any held admission lock."""
        async with factory() as revoker, revoker.begin():
            await revoke_credential(
                revoker,
                service._services.secrets,
                credential_id=credential_id,
                user_id=user_id,
            )

    capture_task = asyncio.create_task(run_capture())
    revoke_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(capture_at_registry.wait(), timeout=15)
        revoke_task = asyncio.create_task(run_revoke())
        blocked = await asyncio.wait_for(
            wait_until_blocked_or_done(
                isolated_engine,
                capture_pid[0],
                revoke_task,
                lock_sql="FROM job_submissions",
                lock_param=None,
            ),
            timeout=15,
        )
        resume_capture.set()
        await asyncio.wait_for(asyncio.gather(capture_task, revoke_task), timeout=15)
    finally:
        resume_capture.set()
        for task in (capture_task, revoke_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (capture_task, revoke_task) if t is not None),
            return_exceptions=True,
        )
    assert blocked
    async with factory() as check:
        persisted = await check.get_one(JobSubmission, job_id)
    assert persisted.log_redaction_by_pattern is True
    assert persisted.cancel_requested_at is not None
