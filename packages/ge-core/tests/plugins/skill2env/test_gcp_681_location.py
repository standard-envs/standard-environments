"""Recovery preserves the durable Batch namespace across deployment changes."""

import json
from unittest.mock import AsyncMock

import pytest
from test_runtime import harness as harness

from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.ports.runner import RunStatus


async def _phase(harness, phase):
    """Reach either live phase through real journal and credential transitions."""
    runner, batch, _, named, request, spec = harness
    handle = await runner.submit(spec)
    if phase == "validation":
        state = ConversionHandle.model_validate_json(handle.external_ref)
        batch.set_state(state.batch_name, "SUCCEEDED")
        await named.write(
            object_name(request.job_id, "generation", "done.json"),
            json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
        )
        await runner.release_auth_rotation(request.job_id)
        handle = await runner.status(handle)
    return handle, ConversionHandle.model_validate_json(handle.external_ref)


@pytest.mark.parametrize("phase", ["generation", "validation"])
@pytest.mark.parametrize("move", ["region", "project", "both"])
async def test_missing_phase_refuses_changed_location_and_recovers_when_restored(
    harness, monkeypatch, phase, move
):
    """Refused recovery preserves intent; restoring configuration permits recovery."""
    runner, batch, _, named, request, _ = harness
    handle, state = await _phase(harness, phase)
    batch.jobs.pop(state.batch_name)
    journal_name = object_name(request.job_id, "control", "handle.json")
    journal = await named.read(journal_name)
    configured = runner.settings.gcpbatch
    project, region = configured.project, configured.region
    if move in ("project", "both"):
        configured.project = "new-project"
    if move in ("region", "both"):
        configured.region = "us-west1"
    create = AsyncMock(wraps=batch.create_job)
    ready = AsyncMock(wraps=runner.ensure_ready)
    code = AsyncMock(wraps=runner._code.env)
    admission = AsyncMock(wraps=runner._admit_phase)
    monkeypatch.setattr(batch, "create_job", create)
    monkeypatch.setattr(runner, "ensure_ready", ready)
    monkeypatch.setattr(runner._code, "env", code)
    monkeypatch.setattr(runner, "_admit_phase", admission)
    with pytest.raises(ValueError, match="launch location.*persisted"):
        await runner.status(handle)
    create.assert_not_awaited()
    ready.assert_not_awaited()
    code.assert_not_awaited()
    admission.assert_not_awaited()
    assert await named.read(journal_name) == journal
    assert state.batch_name not in batch.jobs
    configured.project, configured.region = project, region
    recovered = await runner.status(handle)
    assert recovered.status is RunStatus.RUNNING
    create.assert_awaited_once()
    assert state.batch_name in batch.jobs
    assert ConversionHandle.model_validate_json(recovered.external_ref).batch_name == (
        state.batch_name
    )


@pytest.mark.parametrize("phase", ["generation", "validation"])
@pytest.mark.parametrize("move", ["region", "project"])
async def test_live_old_phase_remains_pollable_after_configuration_change(
    harness, monkeypatch, phase, move
):
    """Existing phases remain pollable by persisted names despite the launch guard."""
    runner, batch, _, _, _, _ = harness
    handle, state = await _phase(harness, phase)
    if move == "region":
        runner.settings.gcpbatch.region = "us-west1"
    else:
        runner.settings.gcpbatch.project = "new-project"
    create = AsyncMock(wraps=batch.create_job)
    ready = AsyncMock(wraps=runner.ensure_ready)
    get = AsyncMock(wraps=batch.get_job)
    monkeypatch.setattr(batch, "create_job", create)
    monkeypatch.setattr(batch, "get_job", get)
    monkeypatch.setattr(runner, "ensure_ready", ready)
    assert (await runner.status(handle)).status is RunStatus.RUNNING
    get.assert_awaited_once_with(state.batch_name)
    create.assert_not_awaited()
    ready.assert_not_awaited()


async def test_location_change_during_admission_refuses_provider_create(
    harness, monkeypatch
):
    """Launch rechecks its namespace after waits before creating a Batch job."""
    runner, batch, _, named, request, _ = harness
    handle, state = await _phase(harness, "generation")
    batch.jobs.pop(state.batch_name)
    journal_name = object_name(request.job_id, "control", "handle.json")
    journal = await named.read(journal_name)
    create = AsyncMock(wraps=batch.create_job)

    async def moved(_request):
        """Simulate a configuration move while phase admission is awaited."""
        runner.settings.gcpbatch.region = "us-west1"

    monkeypatch.setattr(runner, "_admit_phase", moved)
    monkeypatch.setattr(batch, "create_job", create)
    with pytest.raises(ValueError, match="launch location.*persisted"):
        await runner.status(handle)
    create.assert_not_awaited()
    assert await named.read(journal_name) == journal
