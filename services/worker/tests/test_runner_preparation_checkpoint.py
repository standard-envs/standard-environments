"""SQL checkpoints survive a crash before a held poll returns."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobSubmission, RunnerHandle
from ge_api.services.runner_handles import PostgresHandleStore
from ge_api.services.temporal_control import StartedImages
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.testing import FakeImages, Harness, current_labels
from ge_core.ports.runner import RunStatus
from ge_core.runner_contract import REQUIREMENTS_LABEL, worker_runner_contract_digest
from ge_core.runner_images import RunnerImageRequest, repository_of
from ge_worker import store
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy


class HostLost(BaseException):
    """Simulate process loss outside the ordinary status error handler."""


@pytest.mark.parametrize("during_probe", [False, True])
async def test_preparation_checkpoint_survives_cross_host_crash(
    isolated_engine, tmp_path, monkeypatch, during_probe
):
    """The next host retains the pause and commits its credited clock before create."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core import runner_build_admission

    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "worker-admission.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    monkeypatch.setattr(
        runner_build_admission,
        "get_settings",
        lambda: SimpleNamespace(
            runner_publication=SimpleNamespace(admission_signing_key_file=key_path)
        ),
    )
    monkeypatch.setattr(
        runner_build_admission, "admission_public_key", lambda: key.public_key()
    )
    engine = isolated_engine
    factory = async_sessionmaker(engine, expire_on_commit=False)
    first = Harness(tmp_path / "first")
    first.runner._handles = PostgresHandleStore(factory)

    class Images(FakeImages):
        """Allow real adapter metadata validation with an uncached digest read."""

        async def fresh_digest_for(self, reference):
            """Resolve current metadata independently of the ordinary cache."""
            return await self.digest_for(reference)

    first.images = Images("sha256:" + "a" * 64)
    handle = await first.runner.submit(first.spec())
    initial = GcpBatchHandle.model_validate_json(handle.external_ref)
    request = RunnerImageRequest(
        "gcpbatch",
        repository_of(first.settings.runner_image),
        worker_runner_contract_digest(),
        "b" * 40,
        "c" * 64,
    )
    monkeypatch.setattr(GcpBatchRunner, "runner_image_request", lambda *_: request)
    first.images.labels = {**current_labels(), REQUIREMENTS_LABEL: "old"}

    async def start_authorized(sent):
        """Require the real worker signature before exposing the crash seam."""
        runner_build_admission.verify_build_admission(sent)
        return StartedImages(request.workflow_id, "run")

    client = SimpleNamespace(
        start_runner_image=AsyncMock(side_effect=start_authorized),
        runner_image_result=AsyncMock(return_value=None),
    )
    async with factory() as session:
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        row.job_id = handle.job_id
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        row.external_ref = handle.external_ref
        await select_runner_policy(
            session, row.deployment, request, first.runner.runner_image_reference
        )
        await session.commit()

    def service_for(harness):
        """Keep real worker polling and its owned-session/checkpoint transaction."""
        service = make_service(engine, FakeRunner(), WorkerSettings())
        service._sessionmaker = factory
        service._services = replace(
            service._services, runners={"gcpbatch": harness.runner}
        )
        service._placement_observer = lambda *_: None
        service._runner_images_client = lambda: client
        service._schedule_live_preview = lambda _: None
        service._retire_live_if_terminal = lambda *_: None
        return service

    original_write = first.runner._write_handle

    async def crash_after_durable_write(typed):
        """Lose the host only after the handle and its preparation checkpoint commit."""
        await original_write(typed)
        if typed.live().runner_preparation_held_at is not None:
            async with factory() as reader:
                row = await reader.get(JobSubmission, typed.job_id)
                saved = GcpBatchHandle.model_validate_json(row.external_ref)
                if saved.live().runner_preparation_held_at is not None:
                    raise HostLost()

    if during_probe:
        client.runner_image_result.side_effect = HostLost()
    else:
        monkeypatch.setattr(first.runner, "_write_handle", crash_after_durable_write)
    try:
        if during_probe:
            assert await service_for(first).poll_once(handle.job_id, "owner")
            client.runner_image_result.assert_not_awaited()
        with pytest.raises(HostLost):
            await service_for(first).poll_once(handle.job_id, "owner")
        async with factory() as reader:
            row = await reader.get(JobSubmission, handle.job_id)
            saved = GcpBatchHandle.model_validate_json(row.external_ref)
            assert saved.live().runner_preparation_held_at == first.now
            assert not saved.live().job_name
            assert row.runner_image_started_at is not None
        resumed = Harness(tmp_path / "second", first.settings)
        resumed.runner._handles = PostgresHandleStore(factory)
        assert not resumed.runner.job_dir(handle.job_id).exists()
        durable = await resumed.runner.read_typed_handle(handle.job_id)
        assert durable is not None
        assert durable.live().runner_preparation_held_at == first.now
        resumed.batch, resumed.secrets = first.batch, first.secrets
        resumed.named, resumed.cas, resumed.images = (
            first.named,
            first.cas,
            first.images,
        )
        resumed.now = first.now + timedelta(
            seconds=first.settings.placement_total_seconds + 60
        )
        resumed.images.labels = current_labels()
        client.runner_image_result.side_effect = None
        observed = []
        create = resumed.batch.create_job

        async def create_after_sql_checkpoint(spec):
            """Inspect committed SQL state before the first external allocation."""
            async with factory() as reader:
                row = await reader.get(JobSubmission, handle.job_id)
                assert row.runner_image_started_at is None
                observed.append(GcpBatchHandle.model_validate_json(row.external_ref))
            return await create(spec)

        monkeypatch.setattr(resumed.batch, "create_job", create_after_sql_checkpoint)
        assert await service_for(resumed).poll_once(handle.job_id, "owner")
        assert len(resumed.batch.requests) == 1
        assert len(observed) == 1
        checkpoint = observed[0]
        assert checkpoint.live().runner_preparation_held_at is None
        assert checkpoint.live().runner_preparation_slot_acquired_at is not None
        assert checkpoint.placement_started_at == initial.placement_started_at + (
            resumed.now - first.now
        )
        assert not resumed.runner._budget_expired(checkpoint)
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(RunnerHandle).where(RunnerHandle.job_id == handle.job_id)
            )
            row = await cleanup.get(JobSubmission, handle.job_id)
            if row is not None:
                await cleanup.delete(row)
                await cleanup.commit()


@pytest.mark.parametrize("changed", ["owner", "handle"])
async def test_preparation_checkpoint_rechecks_committed_owner_and_handle(
    engine, monkeypatch, changed
):
    """A competing update after commit fences all subsequent phase side effects."""
    from ge_core.gcp_batch.handle import PhaseRecord
    from ge_worker.service import JobService

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as writer:
        row = await store.enqueue(writer, harbor_job_config={}, environment="gcpbatch")
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        typed = GcpBatchHandle(
            job_id=row.job_id, project="p", region="r", bucket="b", agent=PhaseRecord()
        )
        row.external_ref = typed.model_dump_json()
        job_id = row.job_id
        await writer.commit()
    service = JobService.__new__(JobService)
    service._sessionmaker = factory
    original = AsyncSession.scalar
    committed = typed.model_copy(update={"cancel_requested": True}).model_dump_json()

    async def replace_after_commit(session, statement, **kwargs):
        """Change ownership or handle after the first durable checkpoint commit."""
        if statement._for_update_arg is None and statement.get_execution_options().get(
            "populate_existing"
        ):
            async with factory() as writer:
                row = await writer.get(JobSubmission, job_id)
                if changed == "owner":
                    row.workflow_run_id = "replacement"
                else:
                    row.external_ref = typed.model_copy(
                        update={"budget_expired": True}
                    ).model_dump_json()
                await writer.commit()
        return await original(session, statement, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", replace_after_commit)
    try:
        async with service._owned_session(job_id, "owner") as session:
            row = await session.get(JobSubmission, job_id)
            with pytest.raises(store.StaleRun, match="lost its preparation checkpoint"):
                await service._checkpoint_runner_preparation(
                    session, row, committed, True
                )
    finally:
        async with factory() as writer:
            row = await writer.get(JobSubmission, job_id)
            await writer.delete(row)
            await writer.commit()
