"""A prepared runner launch pins the stored digest and does not call the registry."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from test_durability import FakeRunner, make_service

from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.testing import FakeImages, MemoryHandleStore, batch_settings
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import RunnerImageRequest
from ge_worker.service import HOLD_RETRY
from ge_worker.settings import WorkerSettings


class _CountingImages(FakeImages):
    """Count every registry read and still answer like the stock fake."""

    def __init__(self, digest: str) -> None:
        """Start the registry-call counter at zero."""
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
        """Count a probe and report the stored digest missing."""
        nonlocal inspected
        del reference
        inspected += 1
        return [f"runner_image_missing: {digest}"], None

    def pin(reference):
        """Remember the digest this launch would submit."""
        pinned = FakeRunner()
        pinned._job_runner_image = reference
        return pinned

    def request(_provider):
        """The repository this stored digest belongs to."""
        return RunnerImageRequest("gcpbatch", repository, "a" * 16, "b" * 40)

    def runner_for(*_args, **_kwargs):
        """The fake runner standing in for this job."""
        return runner

    runner.inspect_runner_image = inspect
    runner.for_runner_image = pin
    runner.runner_image_request = request
    service = make_service(SimpleNamespace(), runner, WorkerSettings())
    identity = "workflow"
    monkeypatch.setattr(service, "_runner_for", runner_for)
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


async def test_the_first_agent_place_submits_a_missing_digest(
    monkeypatch,
) -> None:
    """A deleted digest is selected for Batch after the phase checkpoint."""
    repository = "registry.test/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    runner = FakeRunner()
    inspected = 0

    async def inspect(reference=None):
        """Count a probe and report the stored digest missing."""
        nonlocal inspected
        del reference
        inspected += 1
        return [f"runner_image_missing: {digest}"], None

    def request(_provider):
        """The repository this stored digest belongs to."""
        return RunnerImageRequest("gcpbatch", repository, "a" * 16, "b" * 40)

    def runner_for(*_args, **_kwargs):
        """The fake runner standing in for this job."""
        return runner

    runner.inspect_runner_image = inspect
    runner.runner_image_request = request
    service = make_service(SimpleNamespace(), runner, WorkerSettings())
    identity = "workflow"
    monkeypatch.setattr(service, "_runner_for", runner_for)
    monkeypatch.setattr(
        service, "_runner_policy_identity", AsyncMock(return_value=identity)
    )
    job = _bound_job(digest, identity)
    job.status = RunStatus.RUNNING
    job.runner_image_run_id = "run"
    job.runner_image_started_at = datetime.now(UTC)
    job.external_ref = GcpBatchHandle(
        job_id=uuid4(),
        project="proj",
        region="us-east1",
        bucket="bucket",
        agent=PhaseRecord(),
    ).model_dump_json()

    assert await service._prepare_runner_image(AsyncMock(), job) is None

    assert inspected == 0
    assert runner.selected_runner_image == digest
    assert job.runner_image_started_at is None


async def test_a_restored_agent_hold_still_probes(monkeypatch) -> None:
    """A row already waiting on its runner image keeps that probe and deadline."""
    repository = "registry.test/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    runner = FakeRunner()
    inspected = 0

    async def inspect(reference=None):
        """Count a probe and report the stored digest missing."""
        nonlocal inspected
        del reference
        inspected += 1
        return [f"runner_image_missing: {digest}"], None

    def request(_provider):
        """The repository this stored digest belongs to."""
        return RunnerImageRequest("gcpbatch", repository, "a" * 16, "b" * 40)

    def runner_for(*_args, **_kwargs):
        """The fake runner standing in for this job."""
        return runner

    runner.inspect_runner_image = inspect
    runner.runner_image_request = request
    service = make_service(SimpleNamespace(), runner, WorkerSettings())
    identity = "workflow"
    monkeypatch.setattr(service, "_runner_for", runner_for)
    monkeypatch.setattr(
        service, "_runner_policy_identity", AsyncMock(return_value=identity)
    )
    held_at = datetime.now(UTC)
    job = _bound_job(digest, identity)
    job.status = RunStatus.RUNNING
    job.runner_image_run_id = "run"
    job.runner_image_started_at = held_at
    job.wait_reason = "runner_image"
    job.external_ref = GcpBatchHandle(
        job_id=uuid4(),
        project="proj",
        region="us-east1",
        bucket="bucket",
        agent=PhaseRecord(),
    ).model_dump_json()

    assert await service._prepare_runner_image(AsyncMock(), job) == HOLD_RETRY
    assert inspected == 1
    assert job.runner_image_started_at == held_at


async def test_a_grader_place_still_probes_the_stored_digest(monkeypatch) -> None:
    """A later phase still reads the registry before it places."""
    repository = "registry.test/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    runner = FakeRunner()
    inspected = 0

    async def inspect(reference=None):
        """Count a probe and report the stored digest missing."""
        nonlocal inspected
        del reference
        inspected += 1
        return [f"runner_image_missing: {digest}"], None

    def request(_provider):
        """The repository this stored digest belongs to."""
        return RunnerImageRequest("gcpbatch", repository, "a" * 16, "b" * 40)

    def runner_for(*_args, **_kwargs):
        """The fake runner standing in for this job."""
        return runner

    runner.inspect_runner_image = inspect
    runner.runner_image_request = request
    service = make_service(SimpleNamespace(), runner, WorkerSettings())
    identity = "workflow"
    monkeypatch.setattr(service, "_runner_for", runner_for)
    monkeypatch.setattr(
        service, "_runner_policy_identity", AsyncMock(return_value=identity)
    )
    job = _bound_job(digest, identity)
    job.status = RunStatus.RUNNING
    job.runner_image_run_id = "run"
    job.runner_image_started_at = None
    job.external_ref = GcpBatchHandle(
        job_id=uuid4(),
        project="proj",
        region="us-east1",
        bucket="bucket",
        phase=BatchPhase.GRADER,
        agent=PhaseRecord(),
        grader=PhaseRecord(),
    ).model_dump_json()

    assert await service._prepare_runner_image(AsyncMock(), job) == HOLD_RETRY
    assert inspected == 1


async def test_a_job_pin_skips_the_registry(tmp_path) -> None:
    """The digest a bound launch submits is not looked up."""
    repository = "registry.test/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    images = _CountingImages("sha256:" + "b" * 64)

    async def clients():
        """Hand back the counting image client."""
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
