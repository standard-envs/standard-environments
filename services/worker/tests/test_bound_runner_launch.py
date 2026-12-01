"""A prepared runner launch pins the stored digest and does not call the registry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_durability import FakeRunner, make_service

from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.gcp_batch.testing import FakeImages, MemoryHandleStore, batch_settings
from ge_core.runner_images import RunnerImageRequest
from ge_worker.settings import WorkerSettings


class _CountingImages(FakeImages):
    """Count every registry read and still answer like the stock fake."""

    def __init__(self, digest: str) -> None:
        super().__init__(digest)
        self.calls = 0

    async def digest_for(self, reference: str) -> str:
        """Record a tag lookup, then answer it."""
        self.calls += 1
        return await super().digest_for(reference)

    async def confirm(self, reference: str) -> None:
        """Record a pin check, then answer it."""
        self.calls += 1
        await super().confirm(reference)

    async def metadata_for(self, reference: str):
        """Record a config read, then answer it."""
        self.calls += 1
        return await super().metadata_for(reference)

    async def fresh_digest_for(self, reference: str) -> str:
        """Record a fresh lookup. A digest is returned as itself."""
        self.calls += 1
        if "@sha256:" in reference:
            return reference
        return await super().digest_for(reference)


def _bound_job(digest: str, identity: str) -> SimpleNamespace:
    """A row that already finished preparation for `digest`."""
    return SimpleNamespace(
        environment="gcpbatch",
        runner_image_workflow_id=identity,
        runner_image_digest=digest,
        runner_image_started_at=None,
        runner_image_error=None,
        external_ref=None,
        harbor_job_config={},
    )


async def test_a_bound_launch_pins_the_stored_digest_without_a_probe(
    monkeypatch,
) -> None:
    """Launch returns the stored digest and does not inspect or delete a verdict."""
    repository = "registry.test/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    runner = FakeRunner()
    inspected = 0

    async def inspect(reference=None):
        nonlocal inspected
        inspected += 1
        return [f"runner_image_missing: {digest}"], None

    def pin(reference):
        pinned = FakeRunner()
        pinned._job_runner_image = reference
        return pinned

    runner.inspect_runner_image = inspect
    runner.for_runner_image = pin
    runner.runner_image_request = lambda _provider: RunnerImageRequest(
        "gcpbatch", repository, "a" * 16, "b" * 40
    )
    service = make_service(SimpleNamespace(), runner, WorkerSettings())
    identity = "workflow"
    monkeypatch.setattr(service, "_runner_for", lambda *_args, **_kwargs: runner)
    monkeypatch.setattr(
        service, "_runner_policy_identity", AsyncMock(return_value=identity)
    )
    job = _bound_job(digest, identity)
    session = AsyncMock()

    pinned = await service._prepared_launch_runner(job, session)

    assert inspected == 0
    assert pinned._job_runner_image == digest
    assert job.runner_image_digest == digest
    session.execute.assert_not_called()


async def test_a_job_pin_skips_the_registry(tmp_path) -> None:
    """The digest a bound launch submits is not looked up."""
    repository = "registry.test/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    images = _CountingImages("sha256:" + "b" * 64)

    async def clients():
        return SimpleNamespace(images=images)

    runner = GcpBatchRunner(
        tmp_path,
        settings=batch_settings(runner_image=repository + ":main"),
        task_cas=None,
        clients=clients,
        handles=MemoryHandleStore(),
    )
    pinned = runner.for_runner_image(digest)

    assert await pinned._runner_image() == digest
    assert images.calls == 0
