"""Generation login release requires durable stop evidence before provider creation."""

import asyncio
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_runtime import harness as harness

from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    object_name,
)
from ge_core.ports.runner import RunStatus


@pytest.fixture
async def pending(harness, monkeypatch):
    """Pause a real submit after secret journaling and before provider creation."""
    runner, batch, secrets, named, request, spec = harness
    entered, resume = asyncio.Event(), asyncio.Event()

    async def admit(_request):
        """Expose the durable secret-intent window before the creator VM exists."""
        entered.set()
        await resume.wait()

    monkeypatch.setattr(runner, "_admit_phase", admit)
    read = AsyncMock(return_value=b'{"tokens":{"refresh_token":"owner-token"}}')
    monkeypatch.setattr(secrets, "read_secret_version", read, raising=False)
    launch = asyncio.create_task(runner.submit(spec))
    await asyncio.wait_for(entered.wait(), 5)
    state = ConversionHandle.model_validate_json(
        (await runner.read_handle(request.job_id)).external_ref
    )
    try:
        yield SimpleNamespace(
            runner=runner,
            batch=batch,
            secrets=secrets,
            named=named,
            request=request,
            state=state,
            resume=resume,
            launch=launch,
            read=read,
        )
    finally:
        resume.set()
        if not launch.done():
            with contextlib.suppress(ValueError):
                await launch


async def test_pending_create_retains_login_until_ordinary_launch(pending):
    """Pending admission cannot release auth merely because its VM is absent."""
    p = pending
    assert await p.runner.read_auth_rotation(p.request.job_id) is None
    await p.runner.release_auth_rotation(p.request.job_id)
    p.read.assert_not_awaited()
    assert p.state.secret_id in p.secrets.payloads
    current = ConversionHandle.model_validate_json(
        (await p.runner.read_handle(p.request.job_id)).external_ref
    )
    assert not current.auth_reconciled
    assert current.secret_version == p.state.secret_version
    p.resume.set()
    assert (await p.launch).status is RunStatus.RUNNING
    assert p.batch.requests[0].secret_env == {}
    assert (
        p.batch.requests[0].plain_env["GE_SKILL2ENV_AUTH_VERSION"]
        == p.state.secret_version
    )
    assert p.state.secret_id in p.secrets.payloads


@pytest.mark.parametrize(
    "proof", ["receipt", "cancel", "error", "failure", "reconciled"]
)
async def test_missing_generation_with_durable_stop_proof_can_release(pending, proof):
    """Durable stop evidence permits release and prevents a stale create."""
    p = pending
    if proof == "receipt":
        await p.named.write(
            object_name(p.request.job_id, "generation", "done.json"),
            json.dumps(
                {"job_id": str(p.request.job_id), "phase": "generation"}
            ).encode(),
        )
    else:
        state = p.state.model_copy()
        if proof == "cancel":
            state.cancel_requested = True
        elif proof == "error":
            state.error = "Skill2Env conversion deadline exceeded"
        elif proof == "failure":
            state.status = RunStatus.FAILED
        else:
            state.auth_reconciled = True
        await p.runner._save(state)
    if proof == "reconciled":
        assert await p.runner.read_auth_rotation(p.request.job_id) is None
        p.read.assert_not_awaited()
    else:
        assert await p.runner.read_auth_rotation(p.request.job_id) is not None
        assert p.read.await_count == 2
    await p.runner.release_auth_rotation(p.request.job_id)
    assert p.state.secret_id not in p.secrets.payloads
    state = ConversionHandle.model_validate_json(
        (await p.runner.read_handle(p.request.job_id)).external_ref
    )
    assert state.auth_reconciled and state.secret_version is None
    p.resume.set()
    if proof == "cancel":
        await p.launch
    else:
        with pytest.raises(ValueError, match="generation credential.*reconciled"):
            await p.launch
    assert not p.batch.requests


async def test_reconciliation_journal_blocks_launch_before_deletion_ack(pending):
    """Reconciled durable state blocks stale auth before the deletion marker exists."""
    p = pending
    state = p.state.model_copy(update={"auth_reconciled": True})
    await p.runner._save(state)
    await p.secrets.delete_secret(state.secret_id)
    assert not await p.named.exists(
        object_name(p.request.job_id, "control", "auth-deleted.json")
    )
    p.resume.set()
    with pytest.raises(ValueError, match="generation credential.*reconciled"):
        await p.launch
    assert not p.batch.requests
