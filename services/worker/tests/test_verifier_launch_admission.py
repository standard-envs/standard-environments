"""The shared worker launch path refuses a job without verifier approval."""

from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import DraftRevisionRun, ValidityGateRun
from ge_api.services import sandbox, trial_analysis
from ge_api.services.jobs import prepare_task_job
from ge_api.services.sandbox import TaskComposeRunRefused
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import materialise_bundle, resolve_task_references, task_reference
from ge_core.harbor.compose_networks import VerifierApprovalRequired
from ge_core.ports.runner import RunHandle
from ge_core.runner_images import prepare_before_launch
from ge_worker import service as worker


@pytest.mark.parametrize("environment", ["docker", "gke"])
async def test_local_launch_uses_fresh_archive_bytes(
    tmp_path, environment, monkeypatch
):
    """Launch and admission read the same source snapshot after cache drift."""
    storage = LocalFileStorage(tmp_path / "store")
    source = tmp_path / "source"
    (source / "environment").mkdir(parents=True)
    (source / "task.toml").write_text("")
    (source / "environment" / "docker-compose.yaml").write_text("services: {}\n")
    stored = await storage.put_dir_layered(source)
    ref = task_reference(stored.digest)
    cache = tmp_path / "cache"
    cached = await materialise_bundle(storage, stored.digest, cache)
    (cached / "task.toml").write_text("# stale local copy\n")
    job = SimpleNamespace(
        job_id=uuid4(),
        kind=worker.HARBOR_RUN_KIND,
        environment=environment,
        harbor_job_config={"tasks": [{"path": ref}]},
    )
    service = object.__new__(worker.JobService)
    service._services = SimpleNamespace(
        storage=storage,
        settings=SimpleNamespace(bundle_root=cache, runner_work_dir=tmp_path / "runs"),
    )
    session = AsyncMock()
    guard = AsyncMock(wraps=sandbox.require_task_compose)
    monkeypatch.setattr(worker, "require_task_compose", guard)

    async with AsyncExitStack() as inputs:
        first = service._fresh_launch_task_root(job, inputs)
        second = service._fresh_launch_task_root(job, inputs)
        assert first is not None and second is not None and first != second
        for launch_root in (first, second):
            [snapshot] = await prepare_task_job(
                job, storage=storage, bundle_root=cache, task_bundle_root=launch_root
            )
            await service._require_job_compose(
                session, job, task_bundle_root=launch_root
            )
            config = resolve_task_references(
                job.harbor_job_config, cache, task_bundle_root=launch_root
            )
            assert config["tasks"] == [{"path": str(snapshot)}]
            assert guard.await_args.args == (snapshot, environment)
            assert snapshot.parent == launch_root
            assert (snapshot / "task.toml").read_text() == ""
            (snapshot / "task.toml").write_text("# changed by the run\n")

    assert not first.exists() and not second.exists()
    assert (cached / "task.toml").read_text() == "# stale local copy\n"
    session.scalar.assert_not_awaited()


def test_runner_removes_task_inputs_at_terminal_cleanup(tmp_path):
    """Inputs handed to the runner are kept through execution and removed at cleanup."""
    service = object.__new__(worker.JobService)
    service._services = SimpleNamespace(
        settings=SimpleNamespace(
            bundle_root=tmp_path / "cache", runner_work_dir=tmp_path
        )
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        kind=worker.HARBOR_RUN_KIND,
        environment="docker",
        harbor_job_config={"tasks": [{"path": task_reference("sha256:" + "a" * 64)}]},
    )
    root = service._fresh_launch_task_root(job, AsyncExitStack())
    assert root is not None and root.is_dir()
    runner = LocalHarborRunner(tmp_path)
    assert runner.discard_secrets(job.job_id).complete
    assert not root.exists()


async def test_analysis_retry_materialises_its_saved_archive_for_launch(
    monkeypatch, tmp_path
):
    """The worker can read the saved analysis task at the path Harbor will use."""
    storage = LocalFileStorage(tmp_path / "store")
    source = tmp_path / "analysis"
    source.mkdir()
    (source / "task.toml").write_text("# saved analysis\n")
    stored = await storage.put_dir_layered(source)
    cache = tmp_path / "cache"
    job = SimpleNamespace(
        job_id=uuid4(),
        attempts=2,
        kind=worker.TRIAL_ANALYZE_KIND,
        environment="docker",
        source_agent_job_id=None,
        retry_of_trial_id=None,
        harbor_job_config={"tasks": [{"path": task_reference(stored.digest)}]},
    )
    service = object.__new__(worker.JobService)
    service._services = SimpleNamespace(
        storage=storage,
        settings=SimpleNamespace(bundle_root=cache, runner_work_dir=tmp_path / "runs"),
    )
    for name in ("_stopped_before_launch", "_owner_suspended", "_prepare_pledge_quote"):
        monkeypatch.setattr(service, name, AsyncMock(return_value=False))
    monkeypatch.setattr(worker.store, "fail_unstarted_launch", AsyncMock())
    monkeypatch.setattr(
        trial_analysis,
        "_load_job",
        AsyncMock(return_value=SimpleNamespace(output_dir="unused")),
    )
    analysis = SimpleNamespace(source_trial_id=uuid4(), bundle_digest=stored.digest)
    trial = SimpleNamespace(job_id=uuid4(), owner_only=True)
    session = AsyncMock(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(side_effect=[analysis, trial]),
    )
    observed = []

    async def inspect_path(_session, _job, *, task_bundle_root):
        """Record the launch input without starting the runner."""
        config = resolve_task_references(
            job.harbor_job_config, cache, task_bundle_root=task_bundle_root
        )
        task_file = Path(config["tasks"][0]["path"]) / "task.toml"
        observed.append(task_file.read_text() if task_file.is_file() else None)
        raise TaskComposeRunRefused("fixture stops before runner handoff")

    monkeypatch.setattr(service, "_require_job_compose", inspect_path)

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    assert observed == ["# saved analysis\n"]


@pytest.mark.parametrize("environment", ["docker", "gke", "gcpbatch"])
@pytest.mark.parametrize("exact_archive", [False, True])
async def test_worker_bundle_approval_matches_the_archive(
    tmp_path, environment, exact_archive
):
    """Both worker paths run real Compose admission against the pinned archive."""
    storage = LocalFileStorage(tmp_path / "store")
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "task.toml").write_text(
        "[verifier]\nenvironment_mode = 'separate'\n"
        "[verifier.environment]\nnetwork_mode = 'public'\n"
    )
    (source / "tests" / "Dockerfile").write_text("FROM scratch\n")
    (source / "tests" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    cgroup: host\n"
    )
    stored = await storage.put_dir_layered(source)
    ref = task_reference(stored.digest)
    job = SimpleNamespace(
        job_id=uuid4(),
        task_id=uuid4(),
        kind=worker.HARBOR_RUN_KIND,
        environment=environment,
        harbor_job_config={"tasks": [{"path": ref}]},
    )
    service = object.__new__(worker.JobService)
    cache = tmp_path / "cache"
    service._services = SimpleNamespace(
        storage=storage,
        settings=SimpleNamespace(bundle_root=cache, runner_work_dir=tmp_path / "runs"),
    )
    approved_digest = stored.digest if exact_archive else "sha256:" + "b" * 64

    async def lookup(query):
        """Approve the one exact stored subject and digest."""
        values = query.compile().params.values()
        if approved_digest in values and job.task_id in values:
            return job.task_id
        return None

    session = AsyncMock(
        get=AsyncMock(return_value=None), scalar=AsyncMock(side_effect=lookup)
    )
    async with AsyncExitStack() as inputs:
        root = service._fresh_launch_task_root(job, inputs)
        if root is not None:
            await prepare_task_job(
                job, storage=storage, bundle_root=cache, task_bundle_root=root
            )
        if exact_archive:
            await service._require_job_compose(session, job, task_bundle_root=root)
        else:
            with pytest.raises(
                TaskComposeRunRefused, match="requires reviewer approval"
            ):
                await service._require_job_compose(session, job, task_bundle_root=root)
    session.scalar.assert_awaited_once()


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
        storage=object(),
        settings=SimpleNamespace(bundle_root=tmp_path, runner_work_dir=tmp_path),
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
    assert (
        terminalize.await_args.kwargs["failure_reason"] == "environment_configuration"
    )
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
@pytest.mark.parametrize("cancel_pending", [False, True], ids=["immediate", "delayed"])
async def test_batch_phase_cancels_a_compose_refusal(
    monkeypatch, tmp_path, refusal, cancel_pending
):
    """Checkpoint the same Compose refusal classification as the claim path."""
    job = worker.JobSubmission(
        job_id=uuid4(),
        kind=worker.HARBOR_RUN_KIND,
        environment="gcpbatch",
        status=worker.RunStatus.RUNNING,
        external_ref="held",
        workflow_run_id="owner",
    )
    service = object.__new__(worker.JobService)

    def validate(_root):
        """Report the parser's failure without running a workload."""
        raise refusal

    async def check(_session, _job):
        """Run the shared Compose check on the phase's admission view."""
        await sandbox.require_task_compose(tmp_path, "gcpbatch", approve_verifier=None)

    cancelled = RunHandle(job_id=job.job_id, status=worker.RunStatus.CANCELLED)
    runner_cancel = AsyncMock(
        return_value=(
            cancelled.model_copy(update={"status": worker.RunStatus.RUNNING})
            if cancel_pending
            else cancelled
        )
    )
    prepare_image = AsyncMock()
    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    monkeypatch.setattr(service, "_require_job_compose", check)
    monkeypatch.setattr(service, "_prepare_runner_image", prepare_image)
    monkeypatch.setattr(service, "_relock_owned", AsyncMock(return_value=job))
    monkeypatch.setattr(service, "_runner_cancel", runner_cancel)

    async def status(*_args, **_kwargs):
        """Run the next-phase hook before the runner could create a VM."""
        await prepare_before_launch()
        pytest.fail("Batch continued to phase launch without verifier approval")

    monkeypatch.setattr(service, "_runner_status", status)
    session = AsyncMock()
    outcome = await service.poll(session, job, finish=False)

    if cancel_pending:
        assert outcome.status is worker.RunStatus.RUNNING
        assert job.terminal_status is None
        assert outcome.error == job.last_error
        monkeypatch.setattr(
            service, "_runner_status", AsyncMock(return_value=cancelled)
        )
        await service.poll(session, job, finish=False)

    runner_cancel.assert_awaited_once()
    prepare_image.assert_not_awaited()
    assert job.terminal_status is worker.RunStatus.FAILED
    assert job.terminal_error.startswith("gcpbatch refused task:")
    assert str(refusal) in job.terminal_error
    assert job.failure_retryable is False
    assert job.failure_reason == "environment_configuration"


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
