"""An older provider observation cannot erase completed validation or its phase."""

import asyncio
import json

import pytest
from test_runtime import harness as harness

from ge_core.plugins.skill2env.contracts import GenerationResult
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_stale_status_observation_preserves_transition(
    harness, monkeypatch, phase
):
    """A delayed poll cannot replace a newer phase or lose the collected result."""
    runner, batch, _, named, request, spec = harness
    handle = await runner.submit(spec)
    generation = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(generation.batch_name, "SUCCEEDED")
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    if phase == "validation":
        await runner.release_auth_rotation(request.job_id)
        handle = await runner.status(handle)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    get, entered, resume = batch.get_job, asyncio.Event(), asyncio.Event()
    first = True

    async def delayed(name):
        """Hold the first provider reply while another worker observes completion."""
        nonlocal first
        view = await get(name)
        if first:
            first = False
            entered.set()
            await resume.wait()
        return view

    monkeypatch.setattr(batch, "get_job", delayed)
    stale = asyncio.create_task(runner.status(handle))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if phase == "generation":
            await runner.release_auth_rotation(request.job_id)
        else:
            batch.set_state(state.batch_name, "SUCCEEDED")
            result = GenerationResult(
                job_id=request.job_id,
                owner_id=request.owner_id,
                source_bundle_digest=request.source.bundle_digest,
                candidates=[],
            )
            await named.write(
                object_name(request.job_id, "validation", "result.json"),
                result.model_dump_json().encode(),
            )
            await named.write(
                object_name(request.job_id, "validation", "done.json"),
                json.dumps(
                    {"job_id": str(request.job_id), "phase": "validation"}
                ).encode(),
            )
        current = await runner.status(handle)
    finally:
        resume.set()
    await stale
    saved = await runner.read_handle(request.job_id)
    if phase == "validation":
        assert await runner.collect(current) == result.model_dump(mode="json")
    assert (
        ConversionHandle.model_validate_json(saved.external_ref).phase == "validation"
    )
    assert saved.status is current.status
    if phase == "validation":
        assert saved.status is RunStatus.SUCCEEDED
