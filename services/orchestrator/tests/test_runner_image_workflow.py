"""Temporal owns runner preparation deduplication and bounded retries."""

import asyncio
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_core.runner_images import (
    RunnerImagePublication,
    RunnerImageRequest,
    publication_from,
)
from ge_core.runner_publications import publication_authority, sign_publication
from ge_orchestrator.runner_image_workflow import (
    RunnerImageWorkflow,
    RunnerPublicationWorkflow,
)


class Builds:
    """Control a real activity without building an expensive image."""

    def __init__(
        self, *, fail: bool = False, permanent: bool = False, publisher=None, key=None
    ) -> None:
        """Count requests and classify a deliberate build failure."""
        self.calls = 0
        self.fail = fail
        self.permanent = permanent
        self.publisher = publisher
        self.key = key

    @activity.defn(name="runner_image_prepare")
    async def prepare(self, request: RunnerImageRequest) -> RunnerImagePublication:
        """The production workflow receives a verified immutable reference."""
        self.calls += 1
        if self.fail:
            raise ApplicationError("registry unavailable", non_retryable=self.permanent)
        await asyncio.sleep(0.05)
        publication = sign_publication(
            request, request.repository + "@sha256:" + "e" * 64, self.key
        )
        if self.publisher is not None:
            await self.publisher.record_runner_publication(publication)
        return publication


async def test_concurrent_launches_join_one_run_and_waiter_cancel_is_local(
    monkeypatch,
) -> None:
    """Many callers share a signed result, and one departing waiter cannot cancel it."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    for target in (
        "ge_api.services.temporal_control.public_key",
        "ge_core.temporal_client.public_key",
    ):
        monkeypatch.setattr(target, lambda: key.public_key())
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"runner-test-{uuid4()}"
        receipt_queue = f"{queue}-receipts"
        client = TemporalDatasetWorkflowClient(
            TemporalSettings(
                dataset_task_queue=receipt_queue, runner_image_task_queue=queue
            ),
            client=env.client,
        )
        builds = Builds(publisher=client, key=key)
        request = RunnerImageRequest(
            "gcpbatch",
            "registry.test/ge/runner",
            "a" * 16,
            "b" * 40,
            publication_authority(key.public_key()),
        )
        async with (
            Worker(
                env.client,
                task_queue=queue,
                workflows=[RunnerImageWorkflow],
                activities=[builds.prepare],
            ),
            Worker(
                env.client,
                task_queue=receipt_queue,
                workflows=[RunnerPublicationWorkflow],
            ),
        ):
            started = await asyncio.gather(
                *(client.start_runner_image(request) for _ in range(10))
            )
            assert len({item.run_id for item in started}) == 1
            assert started[0].run_id is not None
            handle = env.client.get_workflow_handle(
                request.workflow_id, run_id=started[0].run_id
            )
            waiter = asyncio.create_task(handle.result())
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            publication = publication_from(await handle.result())
            assert publication is not None
            assert publication.digest == request.repository + "@sha256:" + "e" * 64
            assert builds.calls == 1
            # A second worker can recover the exact run after a process restart.
            recovered = TemporalDatasetWorkflowClient(
                TemporalSettings(
                    dataset_task_queue=receipt_queue, runner_image_task_queue=queue
                ),
                client=env.client,
            )
            assert (
                await recovered.runner_image_result(
                    request.workflow_id, started[0].run_id
                )
                == request.repository + "@sha256:" + "e" * 64
            )
            assert await recovered.trusted_runner_publication(
                request.provider,
                request.repository,
                request.contract,
                publication.digest,
            )
            assert not await recovered.trusted_runner_publication(
                request.provider,
                request.repository,
                request.contract,
                request.repository + "@sha256:" + "f" * 64,
            )


@pytest.mark.parametrize(("permanent", "attempts"), [(False, 3), (True, 1)])
async def test_build_failure_has_a_finite_retry_budget(
    permanent: bool, attempts: int
) -> None:
    """Transient builds retry three times; incompatible snapshots stop immediately."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"runner-test-{uuid4()}"
        builds = Builds(fail=True, permanent=permanent)
        request = RunnerImageRequest(
            "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
        )
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RunnerImageWorkflow],
            activities=[builds.prepare],
        ):
            with pytest.raises(WorkflowFailureError):
                await env.client.execute_workflow(
                    RunnerImageWorkflow.run,
                    request,
                    id=request.workflow_id,
                    task_queue=queue,
                )
        assert builds.calls == attempts


async def test_mismatched_receipt_signal_preserves_queries_and_later_updates():
    """An unrelated receipt leaves queries and later valid updates functional."""
    from dataclasses import replace

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(key.public_key()),
    )
    original = sign_publication(
        request, request.repository + "@sha256:" + "e" * 64, key
    )
    foreign = sign_publication(
        replace(request, contract="f" * 16),
        request.repository + "@sha256:" + "f" * 64,
        key,
    )
    updated = sign_publication(request, request.repository + "@sha256:" + "d" * 64, key)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"receipt-signal-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[RunnerPublicationWorkflow]
        ):
            handle = await env.client.start_workflow(
                RunnerPublicationWorkflow.run,
                original,
                id=request.publication_workflow_id,
                task_queue=queue,
            )
            assert publication_from(await handle.query("publication")) == original
            await handle.signal("record", foreign)
            assert (
                publication_from(await asyncio.wait_for(handle.query("publication"), 5))
                == original
            )
            await handle.signal("record", updated)
            assert (
                publication_from(await asyncio.wait_for(handle.query("publication"), 5))
                == updated
            )
