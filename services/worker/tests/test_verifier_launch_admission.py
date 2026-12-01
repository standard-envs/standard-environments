"""The shared worker launch path refuses a job without verifier approval."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import DraftRevisionRun, ValidityGateRun
from ge_api.services import sandbox
from ge_api.services.sandbox import TaskComposeRunRefused
from ge_core.bundle import task_reference
from ge_core.harbor.compose_networks import VerifierApprovalRequired
from ge_core.runner_images import prepare_before_launch
from ge_worker import service as worker


@pytest.mark.parametrize("environment", ["docker", "gke", "gcpbatch"])
async def test_worker_refuses_unapproved_verifier_before_launch(
    monkeypatch, tmp_path, environment
):
    """Retained attempts must pass the same approval gate before preparation."""
    job = SimpleNamespace(
        job_id=uuid4(),
        attempts=2,
        kind=worker.HARBOR_RUN_KIND,
        environment=environment,
        retry_of_trial_id=None,
        source_agent_job_id=None,
        harbor_job_config={"tasks": [{"path": task_reference("sha256:" + "1" * 64)}]},
    )
    service = object.__new__(worker.JobService)
    service._services = SimpleNamespace(
        storage=object(), settings=SimpleNamespace(bundle_root=tmp_path)
    )
    for name in ("_stopped_before_launch", "_owner_suspended", "_prepare_pledge_quote"):
        monkeypatch.setattr(service, name, AsyncMock(return_value=False))
    terminalize = AsyncMock()
    monkeypatch.setattr(worker.store, "fail_unstarted_launch", terminalize)
    monkeypatch.setattr(worker, "prepare_task_job", AsyncMock())

    @asynccontextmanager
    async def view(_storage, _digest):
        """Open a bounded view without reaching storage."""
        yield tmp_path

    async def refuse(*_args, **_kwargs):
        """Return the Compose policy's approval refusal for this job."""
        raise TaskComposeRunRefused("requires reviewer approval or owner trust")

    async def prepare(*_args, **_kwargs):
        """Fail if an unapproved job reaches grading preparation."""
        pytest.fail("worker continued preparation without verifier approval")

    monkeypatch.setattr(worker, "admission_view", view)
    monkeypatch.setattr(worker, "require_task_compose", refuse, raising=False)
    monkeypatch.setattr(worker, "prepare_grading_retry", prepare)
    session = AsyncMock(**{"scalar.return_value": job})

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    terminalize.assert_awaited_once()
    assert terminalize.await_args.kwargs["failure_retryable"] is False
    assert (
        "requires reviewer approval or owner trust"
        in terminalize.await_args.kwargs["error"]
    )


@pytest.mark.parametrize(
    "refusal",
    [
        VerifierApprovalRequired("requires reviewer approval"),
        ValueError("invalid Compose structure"),
    ],
)
async def test_batch_phase_cancels_a_compose_refusal(monkeypatch, tmp_path, refusal):
    """A permanent Compose refusal cancels the job instead of retrying the phase."""
    job = SimpleNamespace(
        job_id=uuid4(),
        cancel_requested_at=None,
        external_ref="held",
        output_dir=None,
        terminal_status=None,
        workflow_run_id="owner",
        runner_image_error=None,
        last_error=None,
    )
    service = object.__new__(worker.JobService)

    def validate(_root):
        """Report the parser's failure without running a workload."""
        raise refusal

    async def check(_session, _job):
        """Run the shared Compose check on the phase's admission view."""
        await sandbox.require_task_compose(tmp_path, "gcpbatch", approve_verifier=None)

    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    monkeypatch.setattr(service, "_require_job_compose", check)
    monkeypatch.setattr(service, "_relock_owned", AsyncMock(return_value=job))
    monkeypatch.setattr(
        service,
        "_runner_cancel",
        AsyncMock(return_value=SimpleNamespace(status=worker.RunStatus.RUNNING)),
    )

    async def status(*_args, **_kwargs):
        """Run the next-phase hook before the runner could create a VM."""
        await prepare_before_launch()
        pytest.fail("Batch continued to phase launch without verifier approval")

    monkeypatch.setattr(service, "_runner_status", status)
    outcome = await service.poll(AsyncMock(), job)

    service._runner_cancel.assert_awaited_once()
    assert str(refusal) in outcome.error
    assert job.last_error == outcome.error


@pytest.mark.parametrize(
    ("gate", "draft", "stale_archive", "approved"),
    [
        (False, False, False, True),
        (False, False, True, False),
        (False, True, False, False),
        (True, False, False, True),
        (True, False, True, False),
        (True, True, False, False),
    ],
)
async def test_retained_verifier_approval_uses_its_committed_version_and_archive(
    gate, draft, stale_archive, approved
):
    """Approve only the committed subject whose archive the retained job will run."""
    task_id, job_id, revision_id = uuid4(), uuid4(), uuid4()
    archive_digest = "sha256:" + "a" * 64
    job = SimpleNamespace(
        job_id=job_id,
        task_id=None if gate else task_id,
        kind=worker.GATE_KIND if gate else worker.HARBOR_RUN_KIND,
    )

    async def association(model, identity):
        """Return the persisted draft or committed gate association for this job."""
        if identity != job_id:
            return None
        if model is ValidityGateRun and gate:
            return SimpleNamespace(
                task_id=None if draft else task_id,
                draft_revision_id=revision_id if draft else None,
            )
        if model is DraftRevisionRun and draft and not gate:
            return SimpleNamespace(revision_id=revision_id)
        return None

    async def approved_archive(query):
        """Only the approved catalog row at the exact id and digest is visible."""
        parameters = query.compile().params.values()
        if task_id in parameters and archive_digest in parameters:
            return task_id
        return None

    session = AsyncMock(
        get=AsyncMock(side_effect=association),
        scalar=AsyncMock(side_effect=approved_archive),
    )
    service = object.__new__(worker.JobService)
    pinned = "sha256:" + "b" * 64 if stale_archive else archive_digest

    assert await service._approve_job_verifier(session, job, pinned) is approved
    if draft:
        session.scalar.assert_not_awaited()
