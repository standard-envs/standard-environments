"""The shared worker launch path refuses a job without verifier approval."""

from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import DraftRevisionRun, JobSubmission, Task, ValidityGateRun
from ge_api.services import sandbox, trial_analysis
from ge_api.services.bundle_restore import restore_layered_bundles
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.jobs import prepare_task_job
from ge_api.services.sandbox import TaskComposeRunRefused
from ge_core import layer_manifest
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import materialise_bundle, resolve_task_references, task_reference
from ge_core.gcp_batch.testing import Harness
from ge_core.harbor.compose_networks import VerifierApprovalRequired
from ge_core.models.review import ReviewState
from ge_core.ports.runner import PlacementObserver, RunHandle, SettledPlacement
from ge_core.runner_images import admit_before_create, prepare_before_launch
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


@pytest.mark.parametrize(
    ("environment", "restore"),
    [
        ("docker", False),
        ("gke", False),
        ("gcpbatch", False),
        ("docker", True),
        ("gke", True),
    ],
)
@pytest.mark.parametrize("exact_archive", [False, True])
async def test_worker_bundle_approval_matches_the_archive(
    tmp_path, monkeypatch, environment, restore, exact_archive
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
    script = source / "tests" / "check.sh"
    script.write_text("#!/bin/sh\ntrue\n")
    stored = await (
        storage.put_dir(source) if restore else storage.put_dir_layered(source)
    )
    task_id = uuid4()
    approved_digest = stored.digest if exact_archive else "sha256:" + "b" * 64
    if restore:
        task = Task(
            task_id=task_id,
            archive_digest=stored.digest,
            digest=harbor_content_digest(source),
        )
        report = await restore_layered_bundles(
            AsyncMock(scalars=AsyncMock(return_value=[task])), storage
        )
        assert report.restored == {stored.digest: task.archive_digest}
        assert task.archive_digest != stored.digest
        approved_digest = task.archive_digest
        if not exact_archive:
            # File modes are part of the layered address but not the Harbor digest.
            script.chmod(0o755)
            assert harbor_content_digest(source) == task.digest
            approved_digest = (await storage.put_dir_layered(source)).digest
            assert approved_digest != task.archive_digest
    ref = task_reference(stored.digest)
    job = SimpleNamespace(
        job_id=uuid4(),
        task_id=task_id,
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

    async def lookup(query):
        """Approve the one exact stored subject and digest."""
        values = query.compile().params.values()
        if approved_digest in values and job.task_id in values:
            return SimpleNamespace(
                task_id=job.task_id,
                contributor_id="author",
                state=ReviewState.ACCEPTED,
                visibility=None,
                forked_from_digest=None,
            )
        return None

    session = AsyncMock(
        get=AsyncMock(return_value=None), scalar=AsyncMock(side_effect=lookup)
    )
    encoding_threads = []
    loop_thread = get_ident()
    original_encode = layer_manifest._encode

    def record_encoding(entries, *, version):
        """Record which thread serializes the admission manifest."""
        encoding_threads.append(get_ident())
        return original_encode(entries, version=version)

    async with AsyncExitStack() as inputs:
        root = service._fresh_launch_task_root(job, inputs)
        if root is not None:
            await prepare_task_job(
                job, storage=storage, bundle_root=cache, task_bundle_root=root
            )
        if restore:
            monkeypatch.setattr(layer_manifest, "_encode", record_encoding)
        if exact_archive:
            await service._require_job_compose(session, job, task_bundle_root=root)
        else:
            with pytest.raises(
                TaskComposeRunRefused, match="requires reviewer approval"
            ):
                await service._require_job_compose(session, job, task_bundle_root=root)
    assert session.scalar.await_count == (2 if restore else 1)
    if restore:
        assert encoding_threads and loop_thread not in encoding_threads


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
    prepare_image = AsyncMock(return_value=None)
    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    monkeypatch.setattr(service, "_require_job_compose", check)
    monkeypatch.setattr(service, "_prepare_runner_image", prepare_image)
    monkeypatch.setattr(
        service, "_reacquire_prepared_vm_slot", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(service, "_relock_owned", AsyncMock(return_value=job))
    monkeypatch.setattr(service, "_runner_cancel", runner_cancel)

    async def status(*_args, **_kwargs):
        """Run the next-phase hook before the runner could create a VM."""
        await prepare_before_launch()
        await admit_before_create()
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
    prepare_image.assert_awaited_once()
    assert job.terminal_status is worker.RunStatus.FAILED
    assert job.terminal_error.startswith("gcpbatch refused task:")
    assert str(refusal) in job.terminal_error
    assert job.failure_retryable is False
    assert job.failure_reason == "environment_configuration"


async def test_batch_phase_settles_a_legacy_archive_refusal(monkeypatch):
    """A retained tarball that cannot be admitted fails instead of retrying forever."""
    digest = "sha256:" + "a" * 64
    job = worker.JobSubmission(
        job_id=uuid4(),
        kind=worker.HARBOR_RUN_KIND,
        environment="gcpbatch",
        status=worker.RunStatus.RUNNING,
        external_ref="held",
        workflow_run_id="owner",
        harbor_job_config={"tasks": [{"path": task_reference(digest)}]},
    )
    service = object.__new__(worker.JobService)
    storage = SimpleNamespace(get_prefix=AsyncMock(return_value=b"\x1f"))
    service._services = SimpleNamespace(storage=storage)
    cancelled = RunHandle(job_id=job.job_id, status=worker.RunStatus.CANCELLED)
    runner_cancel = AsyncMock(return_value=cancelled)
    monkeypatch.setattr(service, "_prepare_runner_image", AsyncMock(return_value=None))
    monkeypatch.setattr(
        service, "_reacquire_prepared_vm_slot", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(service, "_relock_owned", AsyncMock(return_value=job))
    monkeypatch.setattr(service, "_runner_cancel", runner_cancel)

    async def status(*_args, **_kwargs):
        """Reach the real archive check without creating a Batch VM."""
        await prepare_before_launch()
        await admit_before_create()
        pytest.fail("Batch reached VM creation with a legacy archive")

    monkeypatch.setattr(service, "_runner_status", status)

    await service.poll(AsyncMock(), job, finish=False)

    storage.get_prefix.assert_awaited_once_with(digest, 1)
    runner_cancel.assert_awaited_once()
    assert job.terminal_status is worker.RunStatus.FAILED
    assert "legacy tarball bundle" in job.terminal_error
    assert job.failure_reason == "runner_image_preparation_failed"
    assert job.failure_retryable is False


@pytest.mark.parametrize("hold", ["image", "worker_capacity", "provider_quota"])
async def test_a_batch_phase_checks_compose_only_when_creating_a_vm(
    monkeypatch, tmp_path, hold
):
    """Held polls skip bundle reads, and create sees a fresh admission decision."""
    harness = Harness(tmp_path)
    spec = harness.spec()
    handle = await harness.runner.submit(spec)
    job = worker.JobSubmission(
        job_id=spec.job_id,
        kind=worker.HARBOR_RUN_KIND,
        environment="gcpbatch",
        status=worker.RunStatus.RUNNING,
        external_ref=handle.external_ref,
        workflow_run_id="owner",
    )
    service = object.__new__(worker.JobService)
    observer = AsyncMock(spec=PlacementObserver)
    observer.cancel_requested.return_value = False
    observer.group_cancelled_at.return_value = None
    observer.group_paused_at.return_value = None
    observer.current_placement.return_value = None
    observer.attempt_ended.return_value = None
    waiting = True

    async def image(_session, _job):
        """Defer the runner image only during the image hold."""
        return 1 if waiting and hold == "image" else None

    async def slot(_session, _job):
        """Keep the worker slot unavailable during its capacity hold."""
        return not (waiting and hold == "worker_capacity")

    async def status(_job, handle, *, session):
        """Advance the fake-provider runner under the worker's callbacks."""
        return await harness.runner.status(handle, observer=observer)

    async def placement(*_args, **_kwargs):
        """Report zero eligible quota until the provider hold clears."""
        if waiting and hold == "provider_quota":
            return SettledPlacement(0, quota_paced={"wave_size": 0})
        return None

    async def validate(_session, _job):
        """Check admission runs before the adapter requests a Batch job."""
        assert not harness.batch.requests

    observer.attempt_started.side_effect = placement
    validate_compose = AsyncMock(side_effect=validate)
    monkeypatch.setattr(service, "_require_job_compose", validate_compose)
    monkeypatch.setattr(service, "_prepare_runner_image", image)
    monkeypatch.setattr(service, "_reacquire_prepared_vm_slot", slot)
    monkeypatch.setattr(service, "_runner_status", status)
    monkeypatch.setattr(service, "_checkpoint_runner_preparation", AsyncMock())
    monkeypatch.setattr(service, "_record_provider_metadata", AsyncMock())
    monkeypatch.setattr(service, "_schedule_live_preview", lambda _job: None)

    session = AsyncMock()
    for _ in range(2):
        assert (
            await service.poll(session, job, finish=False)
        ).status is worker.RunStatus.RUNNING
        assert not harness.batch.requests
    validate_compose.assert_not_awaited()

    waiting = False
    await service.poll(session, job, finish=False)

    validate_compose.assert_awaited_once_with(session, job)
    assert len(harness.batch.requests) == 1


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
            return SimpleNamespace(
                task_id=task_id,
                contributor_id="author",
                state=ReviewState.ACCEPTED,
                visibility=None,
                forked_from_digest=None,
            )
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


@pytest.mark.parametrize(
    ("config", "in_place", "refused"),
    [
        ({}, False, True),
        ({}, True, True),
        ({"start_sh": {"args": []}}, True, False),
        # Our grader starts these services itself, as for an ordinary run.
        ({"start_sh": {"args": []}}, False, True),
    ],
)
async def test_only_a_launcher_that_grades_skips_the_compose_policy(
    tmp_path: Path, config: dict[str, object], in_place: bool, refused: bool
) -> None:
    """Submit admits such a launch without the policy, so the worker must not refuse."""
    storage = LocalFileStorage(tmp_path / "store")
    source = tmp_path / "source"
    (source / "environment").mkdir(parents=True)
    (source / "task.toml").write_text("")
    (source / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    privileged: true\n"
    )
    stored = await storage.put_dir_layered(source)
    job = SimpleNamespace(
        environment="gcpbatch",
        sandbox_graded_in_place=in_place,
        harbor_job_config={"tasks": [{"path": task_reference(stored.digest)}]} | config,
    )
    service = object.__new__(worker.JobService)
    service._services = SimpleNamespace(storage=storage)
    with pytest.raises(TaskComposeRunRefused) if refused else nullcontext():
        await service._require_job_compose(AsyncMock(), job)


@pytest.mark.parametrize("environment", ["docker", "gke", "gcpbatch"])
@pytest.mark.parametrize("gate", [True, False])
async def test_worker_checks_foreign_agent_privilege_on_retained_jobs(
    tmp_path, environment, gate
):
    """The retained job's task or gate association controls privileged Compose."""
    from ge_core.models.task import TaskVisibility

    storage = LocalFileStorage(tmp_path / "store")
    source = tmp_path / "task"
    (source / "environment").mkdir(parents=True)
    (source / "task.toml").write_text("[metadata.ge]\nprivileged_environment = true\n")
    (source / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    privileged: true\n"
    )
    stored = await storage.put_dir_layered(source)
    cache = tmp_path / "cache"
    await materialise_bundle(storage, stored.digest, cache)
    parent = SimpleNamespace(
        digest="sha256:" + "a" * 64,
        state="draft",
        visibility="public_fork",
        contributor_id="other",
        parent_digest="sha256:" + "b" * 64,
    )
    task = Task(
        task_id=uuid4(),
        archive_digest=stored.digest,
        contributor_id="writer",
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent.digest,
        digest="sha256:" + "c" * 64,
    )
    job = JobSubmission(
        job_id=uuid4(),
        kind=worker.GATE_KIND if gate else worker.HARBOR_RUN_KIND,
        task_id=None if gate else task.task_id,
        environment=environment,
        submitted_by="teammate",
        harbor_job_config={"tasks": [{"path": task_reference(stored.digest)}]},
    )
    rows: dict[tuple[type, UUID], object] = {(Task, task.task_id): task}
    if gate:
        rows[ValidityGateRun, job.job_id] = ValidityGateRun(
            job_id=job.job_id, task_id=task.task_id, digest=task.digest
        )
    session = AsyncMock()
    session.get.side_effect = lambda model, key: rows.get((model, key))
    session.execute.return_value = SimpleNamespace(all=lambda: [parent])
    service = object.__new__(worker.JobService)
    service._services = Mock(
        storage=storage, settings=SimpleNamespace(bundle_root=cache)
    )
    with pytest.raises(TaskComposeRunRefused, match="privileged"):
        await service._require_job_compose(session, job)
    parent.state = "accepted"
    await service._require_job_compose(session, job)
