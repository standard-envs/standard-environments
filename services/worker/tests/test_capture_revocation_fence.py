"""The launch capture's credential-free and revocation paths."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_job_submission import FakeRunner, make_service

from ge_api.db.tables import JobCredential, JobSubmission, User, UserCredential
from ge_api.services.credentials import lock_secret_registry, revoke_credential
from ge_api.services.job_log_redaction import JobLogRedactionUnavailable
from ge_core.models.credential import (
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
    CredentialRole,
)
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.identity import Role
from ge_core.ports.runner import JobSpec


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
