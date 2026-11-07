"""Real SQL transactions keep build checkpoints bound to the selected policy."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_runner_selected_policy import selected, worker

from ge_api.db.tables import JobSubmission, RunnerPreparationPolicy
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import HOLD_RETRY


async def inspect_build_candidate(reference=None):
    """The configured tag needs a build while its exact published digest is valid."""
    if reference is None:
        return ["runner_image_behind_contract: old"], None
    return [], reference


@pytest.mark.parametrize(
    "boundary", ["start", "checkpoint", "result", "unchanged", "cancel_during_result"]
)
async def test_selected_policy_stays_current_across_build_checkpoints(
    engine, monkeypatch, boundary
):
    """Released transactions cannot let an old pool consume a superseded result."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    digest = request.repository + "@sha256:" + "c" * 64
    new = replace(request, contract="d" * 16)
    started_at = datetime.now(UTC) - timedelta(minutes=4)
    rotation = None
    async with factory() as session:
        service, runner = worker(session, request, reference)
        service._services = replace(
            service._services,
            settings=service._services.settings.model_copy(
                update={"deployment": "checkpoint-" + uuid4().hex}
            ),
        )
        await selected(session, service, request, reference)
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        job_id = row.job_id
        row.deployment = service.deployment
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        row.runner_image_workflow_id = preparation_identity(
            request.workflow_id, reference
        )
        row.runner_image_started_at = started_at
        await session.commit()
        runner.inspect_runner_image = AsyncMock(side_effect=inspect_build_candidate)
        runner.select_runner_image = Mock()
        monkeypatch.setattr(
            "ge_core.runner_build_admission.issue_build_admission", lambda r: r
        )

        async def rotate():
            """Publish the new policy using an independent SQL transaction."""
            async with factory() as controller:
                await controller.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                await selected(controller, service, new, reference)
                await controller.commit()

        async def start(_):
            """Rotate after the pre-start commit before returning the exact run."""
            if boundary == "start":
                await rotate()
            return SimpleNamespace(run_id="exact-build")

        async def result(*_):
            """A selected-policy writer must block while the old result is consumed."""
            nonlocal rotation
            if boundary == "result":
                rotation = asyncio.create_task(rotate())
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(rotation), timeout=0.1)
            if boundary == "cancel_during_result":
                async with factory() as cancelling:
                    await cancelling.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
                    await cancelling.execute(
                        sa.update(JobSubmission)
                        .where(JobSubmission.job_id == job_id)
                        .values(cancel_requested_at=datetime.now(UTC))
                    )
                    await cancelling.commit()
            return digest

        client = SimpleNamespace(
            start_runner_image=AsyncMock(side_effect=start),
            runner_image_result=AsyncMock(side_effect=result),
        )
        monkeypatch.setattr(service, "_runner_images_client", lambda: client)
        commit = session.commit
        commits = 0

        async def checkpoint():
            """Rotate only after the exact-run checkpoint really releases its locks."""
            nonlocal commits
            await commit()
            commits += 1
            if boundary == "checkpoint" and commits == 2:
                await rotate()

        monkeypatch.setattr(session, "commit", checkpoint)
        try:
            assert await service._prepare_runner_image(session, row) == HOLD_RETRY
            client.runner_image_result.assert_not_awaited()
            runner.select_runner_image.assert_not_called()
            assert row.runner_image_started_at == started_at
            outcome = (
                HOLD_RETRY
                if boundary == "start"
                else await service._prepare_runner_image(session, row)
            )
            if boundary in ("start", "checkpoint"):
                assert outcome == HOLD_RETRY
                assert row.wait_reason == "runner_image"
                assert row.last_error is not None
                assert "selected worker policy" in row.last_error
                assert row.runner_image_started_at == started_at
                assert row.runner_image_digest is None
                assert row.runner_image_error is None
                assert row.runner_image_workflow_id == preparation_identity(
                    request.workflow_id, reference
                )
                assert row.runner_image_run_id == (
                    "exact-build" if boundary == "checkpoint" else None
                )
                client.runner_image_result.assert_not_awaited()
                runner.select_runner_image.assert_not_called()
            else:
                assert outcome is None
                assert row.runner_image_digest == digest
                assert row.runner_image_run_id == "exact-build"
                assert row.runner_image_started_at is None
                runner.select_runner_image.assert_called_once_with(digest)
            await commit()
            if rotation is not None:
                await rotation
            if boundary == "cancel_during_result":
                await session.refresh(row)
                assert row.cancel_requested_at is not None
        finally:
            await session.rollback()
            if rotation is not None:
                await asyncio.gather(rotation, return_exceptions=True)
            async with factory() as cleanup:
                await cleanup.execute(
                    sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
                )
                await cleanup.execute(
                    sa.delete(RunnerPreparationPolicy).where(
                        RunnerPreparationPolicy.deployment == service.deployment
                    )
                )
                await cleanup.commit()


@pytest.mark.parametrize("change", ["cancel", "owner", "proof"])
async def test_run_checkpoint_defers_result_after_job_changes(
    engine, monkeypatch, change
):
    """Cancellation and replacement proof survive the released exact-run checkpoint."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    digest = request.repository + "@sha256:" + "c" * 64
    async with factory() as session:
        service, runner = worker(session, request, reference)
        service._services = replace(
            service._services,
            settings=service._services.settings.model_copy(
                update={"deployment": "checkpoint-" + uuid4().hex}
            ),
        )
        await selected(session, service, request, reference)
        row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
        job_id = row.job_id
        row.deployment = service.deployment
        row.status = RunStatus.RUNNING
        row.workflow_run_id = "owner"
        row.runner_image_workflow_id = preparation_identity(
            request.workflow_id, reference
        )
        row.runner_image_started_at = datetime.now(UTC) - timedelta(minutes=4)
        await session.commit()
        runner.inspect_runner_image = AsyncMock(side_effect=inspect_build_candidate)
        runner.select_runner_image = Mock()
        client = SimpleNamespace(
            start_runner_image=AsyncMock(
                return_value=SimpleNamespace(run_id="exact-build")
            ),
            runner_image_result=AsyncMock(return_value=digest),
        )
        monkeypatch.setattr(service, "_runner_images_client", lambda: client)
        monkeypatch.setattr(
            "ge_core.runner_build_admission.issue_build_admission", lambda r: r
        )
        commit = session.commit
        commits = 0
        new_digest = request.repository + "@sha256:" + "e" * 64
        changes: dict[str, dict[str, Any]] = {
            "cancel": {"cancel_requested_at": datetime.now(UTC)},
            "owner": {"workflow_run_id": "replacement-owner"},
            "proof": {
                "runner_image_workflow_id": "replacement-identity",
                "runner_image_run_id": "replacement-run",
                "runner_image_digest": new_digest,
                "runner_image_error": "replacement-error",
            },
        }
        values = changes[change]

        async def checkpoint():
            """Change the durable row in a separate session after checkpoint commit."""
            nonlocal commits
            await commit()
            commits += 1
            if commits == 2:
                async with factory() as other:
                    await other.execute(
                        sa.update(JobSubmission)
                        .where(JobSubmission.job_id == job_id)
                        .values(**values)
                    )
                    await other.commit()

        monkeypatch.setattr(session, "commit", checkpoint)
        try:
            assert await service._prepare_runner_image(session, row) == HOLD_RETRY
            client.runner_image_result.assert_not_awaited()
            runner.select_runner_image.assert_not_called()
            await session.rollback()
            async with factory() as observer:
                persisted = await observer.get(JobSubmission, job_id)
                for name, value in values.items():
                    assert getattr(persisted, name) == value
        finally:
            await session.rollback()
            async with factory() as cleanup:
                await cleanup.execute(
                    sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
                )
                await cleanup.execute(
                    sa.delete(RunnerPreparationPolicy).where(
                        RunnerPreparationPolicy.deployment == service.deployment
                    )
                )
                await cleanup.commit()
