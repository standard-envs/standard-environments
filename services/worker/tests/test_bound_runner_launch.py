"""A prepared runner launch uses the stored digest and does not call the registry."""

from dataclasses import replace
from unittest.mock import AsyncMock

from test_durability import FakeRunner, make_service

from ge_api.db.tables import PreparationBuild
from ge_core.gcp_batch.testing import FakeImages, Harness, batch_settings
from ge_core.ports.runner import RunStatus
from ge_core.runner_contract import worker_runner_contract_digest
from ge_core.runner_images import RunnerImageRequest
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy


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


async def test_a_bound_runner_launch_makes_no_registry_call(
    session, tmp_path, monkeypatch
) -> None:
    """Launch uses the ready preparation_builds digest and leaves that row in place."""
    repository = "us-east1-docker.pkg.dev/proj/ge/runner"
    reference = repository + ":main"
    digest = repository + "@sha256:" + "a" * 64
    harness = Harness(tmp_path, batch_settings(runner_image=reference))
    images = _CountingImages("sha256:" + "b" * 64)
    harness.images = images
    request = RunnerImageRequest(
        "gcpbatch", repository, worker_runner_contract_digest(), "a" * 40, "c" * 64
    )
    monkeypatch.setattr(
        harness.runner, "runner_image_request", lambda _: request, raising=False
    )
    spec = harness.spec()
    row = await store.enqueue(
        session,
        harbor_job_config={**spec.harbor_job_config, "agents": [{"name": "nop"}]},
        environment="gcpbatch",
    )
    row.sandbox_project_id = spec.environment_kwargs["project_id"]
    row.sandbox_region = spec.environment_kwargs["region"]
    row.status = RunStatus.RUNNING
    row.attempts = 1
    row.workflow_run_id = "owner"
    row.runner_image_workflow_id = preparation_identity(
        request.workflow_id, harness.runner.runner_image_reference
    )
    row.runner_image_digest = digest
    service = make_service(session, FakeRunner(), WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": harness.runner})
    monkeypatch.setattr(service, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(service, "_placement_observer", lambda *_: None)
    monkeypatch.setattr(service, "_task_secret_names", AsyncMock(return_value=set()))
    session.add(
        PreparationBuild(
            deployment=service.deployment,
            workflow_id=request.workflow_id,
            kind="runner_image",
            environment="gcpbatch",
            state="ready",
            digest=digest,
            run_id="built",
        )
    )
    await select_runner_policy(
        session, service.deployment, request, harness.runner.runner_image_reference
    )
    await session.commit()

    await service.claim_and_launch(session, claimed_job=row, run_id="owner")
    await session.commit()
    await session.refresh(row)

    assert images.calls == 0
    assert row.runner_image_digest == digest
    verdict = await session.get(
        PreparationBuild, (service.deployment, request.workflow_id)
    )
    assert verdict is not None and verdict.state == "ready" and verdict.digest == digest
    await service.poll(session, row)
    assert [item.image for item in harness.batch.requests] == [digest]
