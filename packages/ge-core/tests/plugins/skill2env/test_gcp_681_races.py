"""Async launch races and persisted Batch locations preserve conversion ownership."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from test_runtime import harness as harness

from ge_core.gcp_batch.client import BatchJobExists, BatchJobMissing
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.ports.runner import RunStatus, RuntimeState


@pytest.fixture
def validation(harness, monkeypatch):
    """Use the production revalidation request and provider missing-job semantics."""
    runner, batch, secrets, named, request, spec = harness
    request = request.model_copy(
        update={
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": "sha256:" + "d" * 64,
            "revalidate_archive_digest": "sha256:" + "e" * 64,
        }
    )
    spec = spec.model_copy(
        update={"harbor_job_config": {"skill2env": request.model_dump(mode="json")}}
    )
    cancel = batch.cancel_job

    async def provider_cancel(name):
        """Match Google's NotFound translation when cancellation precedes creation."""
        if name not in batch.jobs:
            raise BatchJobMissing(name)
        await cancel(name)

    monkeypatch.setattr(batch, "cancel_job", provider_cancel)
    return runner, batch, secrets, named, request, spec


@pytest.mark.parametrize("barrier", ["readiness", "code", "admission"])
async def test_cancel_during_launch_wait_prevents_create(
    validation, monkeypatch, barrier
):
    """A cancelled durable intent cannot create after any launch prerequisite wait."""
    runner, batch, _, _, request, spec = validation
    entered, resume = asyncio.Event(), asyncio.Event()
    if barrier == "readiness":
        target, attribute = runner, "ensure_ready"
    elif barrier == "code":
        target, attribute = runner._code, "env"
    else:
        target, attribute = runner, "_admit_phase"
    original = getattr(target, attribute)
    calls = 0

    async def pause(*args, **kwargs):
        """Suspend launch readiness after submit journals its intent."""
        nonlocal calls
        calls += 1
        if barrier != "readiness" or calls == 2:
            entered.set()
            await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, attribute, pause)
    launch = asyncio.create_task(runner.submit(spec))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        cancelled = await runner.cancel(await runner.read_handle(request.job_id))
        assert cancelled.status is RunStatus.CANCELLED
    finally:
        resume.set()
    current = await launch
    assert not batch.requests
    assert current.status is RunStatus.CANCELLED
    saved = ConversionHandle.model_validate_json(
        (await runner.read_handle(request.job_id)).external_ref
    )
    assert saved.status is RunStatus.CANCELLED and saved.cancel_requested


@pytest.mark.parametrize("outcome", ["created", "uncertain", "adopted"])
async def test_cancel_across_provider_create_stops_created_job(
    validation, monkeypatch, outcome
):
    """Cancelled creates stop after successful, uncertain or duplicate replies."""
    runner, batch, _, _, request, spec = validation
    entered, resume = asyncio.Event(), asyncio.Event()
    create = batch.create_job

    async def delayed_create(phase_request):
        """Create only after cancellation, then reproduce the provider's reply shape."""
        entered.set()
        await resume.wait()
        view = await create(phase_request)
        if outcome == "uncertain":
            raise OSError("create response lost")
        if outcome == "adopted":
            raise BatchJobExists(view.name)
        return view

    monkeypatch.setattr(batch, "create_job", delayed_create)
    launch = asyncio.create_task(runner.submit(spec))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        cancelled = await runner.cancel(await runner.read_handle(request.job_id))
        assert cancelled.status is RunStatus.CANCELLED
    finally:
        resume.set()
    if outcome == "uncertain":
        with pytest.raises(OSError, match="create response lost"):
            await launch
    else:
        assert (await launch).status is RunStatus.CANCELLED
    name = runner._batch_name(request.job_id, "validation")
    assert batch.cancelled == [name]
    assert batch.jobs[name].state == "CANCELLED"
    assert (await runner.read_handle(request.job_id)).status is RunStatus.CANCELLED


@pytest.mark.parametrize("error", [None, "Skill2Env conversion deadline exceeded"])
async def test_stale_save_preserves_terminal_cancellation(validation, error):
    """A stale RUNNING writer preserves terminal cancellation and its failure reason."""
    runner, _, _, named, request, spec = validation
    handle = await runner.submit(spec)
    stale = ConversionHandle.model_validate_json(handle.external_ref)
    current = stale.model_copy(update={"error": error})
    await runner._save(current)
    cancelled = await runner.cancel(handle)
    expected = RunStatus.FAILED if error else RunStatus.CANCELLED
    assert cancelled.status is expected
    await runner._save(stale)
    saved = ConversionHandle.model_validate_json(
        await named.read(object_name(request.job_id, "control", "handle.json"))
    )
    assert saved.status is expected and saved.error == error
    assert saved.cancel_requested


async def test_post_create_cancel_failure_remains_visible(validation, monkeypatch):
    """Failed cancellation propagates while provider probes still report activity."""
    runner, batch, _, _, request, spec = validation
    entered, resume = asyncio.Event(), asyncio.Event()
    create = batch.create_job

    async def delayed_create(phase_request):
        """Hold the provider's create across terminal cancellation of the intent."""
        entered.set()
        await resume.wait()
        return await create(phase_request)

    async def failed_cancel(name):
        """Distinguish a missing pre-create VM from a failed live-job cancellation."""
        if name not in batch.jobs:
            raise BatchJobMissing(name)
        raise OSError("cancel service unavailable")

    monkeypatch.setattr(batch, "create_job", delayed_create)
    monkeypatch.setattr(batch, "cancel_job", failed_cancel)
    launch = asyncio.create_task(runner.submit(spec))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await runner.cancel(await runner.read_handle(request.job_id))
    finally:
        resume.set()
    with pytest.raises(OSError, match="cancel service unavailable"):
        await launch
    assert await runner.runtime_state(request.job_id) is RuntimeState.ACTIVE


@pytest.mark.parametrize("outcome", ["created", "uncertain", "adopted"])
async def test_cancel_uses_create_namespace_after_region_change(
    validation, monkeypatch, outcome
):
    """Cleanup targets the actual create namespace after a persisted region changes."""
    runner, batch, _, _, request, _ = validation
    state = ConversionHandle(
        job_id=request.job_id,
        phase="validation",
        created_at=datetime.now(UTC),
        batch_name=runner._batch_name(request.job_id, "validation"),
        secret_id=f"ge-skill2env-{request.job_id}",
    )
    handle = await runner._save(state)
    runner.settings.gcpbatch.region = "us-west1"
    entered, resume = asyncio.Event(), asyncio.Event()
    create = batch.create_job

    async def delayed_create(phase_request):
        """Return the exact provider name independently of the persisted old intent."""
        entered.set()
        await resume.wait()
        view = await create(phase_request)
        if outcome == "uncertain":
            raise OSError("create response lost")
        if outcome == "adopted":
            raise BatchJobExists(view.name)
        return view

    monkeypatch.setattr(batch, "create_job", delayed_create)
    launch = asyncio.create_task(runner._launch(state))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert (await runner.cancel(handle)).status is RunStatus.CANCELLED
    finally:
        resume.set()
    if outcome == "uncertain":
        with pytest.raises(OSError, match="create response lost"):
            await launch
    else:
        await launch
    actual_name = runner._batch_name(request.job_id, "validation")
    assert batch.cancelled == [actual_name]
    assert batch.jobs[actual_name].state == "CANCELLED"


@pytest.mark.parametrize("move_project", [False, True])
async def test_reconcile_probes_persisted_names_after_provider_move(
    harness, monkeypatch, move_project
):
    """Exact known-job probes stop old VMs without adopting another owner's jobs."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    foreign_id = uuid4()
    foreign_name = state.batch_name.replace(request.job_id.hex, foreign_id.hex)
    batch.jobs[foreign_name] = replace(
        batch.jobs[state.batch_name],
        name=foreign_name,
        labels={"ge-skill2env-managed": "true", "ge-job-id": str(foreign_id)},
    )
    runner.settings.gcpbatch.region = "us-west1"
    if move_project:
        runner.settings.gcpbatch.project = "new-project"
    listed, probes = [], []
    get = batch.get_job

    async def list_current_project(label_filter, *, regions):
        """Match Batch listing's configured project and explicit region scopes."""
        listed.extend(regions)
        prefix = f"projects/{runner.settings.gcpbatch.project}/locations/"
        return [
            view
            for view in batch.jobs.values()
            if view.name.startswith(prefix) and view.region in regions
        ]

    async def probe(name):
        """Record full provider names independently of the client's default project."""
        probes.append(name)
        return await get(name)

    monkeypatch.setattr(batch, "list_jobs", list_current_project)
    monkeypatch.setattr(batch, "get_job", probe)
    batch.async_cancel = True
    report = await runner.reconcile([], [request.job_id])
    assert batch.cancelled == [state.batch_name]
    assert state.batch_name in probes
    assert listed == ["us-west1"]
    assert foreign_name not in probes and foreign_name not in batch.cancelled
    assert state.secret_id in secrets.payloads
    assert not report.deleted_jobs and not report.deleted_secrets


async def test_persisted_name_with_foreign_labels_is_never_adopted(harness):
    """Persisted names cannot authorize cancellation of a differently labelled owner."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.jobs[state.batch_name] = replace(
        batch.jobs[state.batch_name],
        labels={"ge-skill2env-managed": "true", "ge-job-id": str(uuid4())},
    )
    runner.settings.gcpbatch.region = "us-west1"
    report = await runner.reconcile([], [request.job_id])
    assert report.foreign_jobs == [state.batch_name]
    assert not batch.cancelled and not batch.deleted
    assert state.secret_id in secrets.payloads
