"""Production image refusals and phase receipts keep launch boundaries explicit."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_runtime import harness as harness

from ge_core.gcp_batch.registry import ImageResolveError, RegistryImageResolver
from ge_core.plugins.skill2env.contracts import CandidateResult, GenerationResult
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.ports.runner import RunStatus


async def test_production_resolver_refuses_public_sidecar_before_writes(harness):
    """The production inspector refuses unsupported registries before writes."""
    runner, batch, secrets, named, _, spec = harness
    clients = await runner._clients()
    token = AsyncMock(side_effect=AssertionError("cloud token read"))
    transport = httpx.MockTransport(
        lambda request: pytest.fail("unsupported public registry contacted")
    )
    async with httpx.AsyncClient(transport=transport) as http:
        inspected = replace(
            clients, images=RegistryImageResolver(token=token, http=http)
        )

        async def production_clients():
            """Use the production inspector with controlled provider channels."""
            return inspected

        runner._clients = production_clients
        with pytest.raises(ImageResolveError, match="not Artifact Registry"):
            await runner.submit(spec)
    token.assert_not_called()
    assert not batch.requests and not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_oversized_valid_receipt_is_refused_before_acceptance(harness, phase):
    """Valid JSON cannot bypass receipt limits by appending whitespace."""
    runner, batch, _, named, request, spec = harness
    handle = await runner.submit(spec)
    if phase == "validation":
        state = ConversionHandle.model_validate_json(handle.external_ref)
        state.phase = phase
        state.batch_name = runner._batch_name(request.job_id, phase)
        await runner._save(state)
        await runner._launch(state)
    state = ConversionHandle.model_validate_json(
        (await runner.read_handle(request.job_id)).external_ref
    )
    batch.set_state(state.batch_name, "SUCCEEDED")
    payload = json.dumps({"job_id": str(request.job_id), "phase": phase}).encode()
    await named.write(
        object_name(request.job_id, phase, "done.json"), payload + b" " * 4096
    )
    with pytest.raises(ValueError, match="receipt.*too large"):
        await runner.status(handle)


async def test_runtime_receipt_uses_a_bounded_read(harness, monkeypatch):
    """The runtime's exact receipt bytes are accepted without an unbounded download."""
    runner, _, _, named, request, _ = harness
    await named.write(
        object_name(request.job_id, "validation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "validation"}).encode(),
    )
    prefix = AsyncMock(wraps=named.read_prefix)
    read = AsyncMock(wraps=named.read)
    monkeypatch.setattr(named, "read_prefix", prefix)
    monkeypatch.setattr(named, "read", read)
    assert await runner._phase_done(request.job_id, "validation")
    read.assert_not_called()
    prefix.assert_awaited_once()
    assert 0 < prefix.await_args.args[1] <= 4097


@pytest.mark.parametrize("oversized", [False, True])
async def test_validation_result_collection_bounds_transport(
    harness, monkeypatch, oversized
):
    """Eight-candidate results fit; one extra byte refuses before parsing."""
    runner, _, _, named, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    state.phase, state.status = "validation", RunStatus.SUCCEEDED
    await runner._save(state)
    result = GenerationResult(
        job_id=request.job_id,
        owner_id=request.owner_id,
        source_bundle_digest=request.source.bundle_digest,
        candidates=[
            CandidateResult(
                variant=i,
                task_name=f"generation-{request.job_id.hex}-v{i}",
                status="skipped",
                reason_code="creator_skipped",
            )
            for i in range(8)
        ],
    )
    raw = result.model_dump_json().encode()
    limit = 64 * 1024
    await named.write(
        object_name(request.job_id, "validation", "result.json"),
        raw + b" " * (limit + int(oversized) - len(raw)),
    )
    read = AsyncMock(wraps=named.read)
    prefix = AsyncMock(wraps=named.read_prefix)
    monkeypatch.setattr(named, "read", read)
    monkeypatch.setattr(named, "read_prefix", prefix)
    if oversized:
        with pytest.raises(ValueError, match="result.*too large"):
            await runner.collect(handle)
    else:
        assert await runner.collect(handle) == result.model_dump(mode="json")
    result_name = object_name(request.job_id, "validation", "result.json")
    assert all(call.args[0] != result_name for call in read.await_args_list)
    prefix.assert_awaited_once_with(result_name, limit + 1)
