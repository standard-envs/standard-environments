"""Stopped no-version intents fence concurrent credential creation without leases."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_runtime import harness as harness

from ge_core.gcp_batch.client import BatchJobMissing
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle, object_name
from ge_core.ports.runner import RunStatus


@pytest.fixture
async def intent(harness, monkeypatch):
    """Persist the actual pre-credential journal and model provider NotFound replies."""
    runner, batch, _, named, request, _ = harness
    state = ConversionHandle(
        job_id=request.job_id,
        created_at=datetime.now(UTC),
        batch_name=runner._batch_name(request.job_id, "generation"),
        secret_id=f"ge-skill2env-{request.job_id}",
    )
    await named.write(
        object_name(request.job_id, "control", "request.json"),
        request.model_dump_json().encode(),
    )
    await runner._save(state)
    cancel = batch.cancel_job

    async def provider_cancel(name):
        """Translate absent provider jobs just as the production Batch client does."""
        if name not in batch.jobs:
            raise BatchJobMissing(name)
        await cancel(name)

    monkeypatch.setattr(batch, "cancel_job", provider_cancel)
    return harness, state


@pytest.mark.parametrize("unacknowledged_secret", [False, True])
async def test_cancel_crashed_initial_intent_terminalizes_without_auth(
    intent, unacknowledged_secret
):
    """Cancellation cleans absent or unacknowledged secrets without external release."""
    context, state = intent
    runner, batch, secrets, _, request, spec = context
    if unacknowledged_secret:
        await runner._ensure_auth(state, spec.credential.env["CODEX_AUTH_JSON"])
    handle = await runner.read_handle(request.job_id)
    assert (
        ConversionHandle.model_validate_json(handle.external_ref).secret_version is None
    )
    assert (await runner.cancel(handle)).status is RunStatus.CANCELLED
    calls = secrets.ensure_calls
    assert (await runner.submit(spec)).status is RunStatus.CANCELLED
    assert secrets.ensure_calls == calls and not secrets.payloads
    assert not batch.requests
    saved = ConversionHandle.model_validate_json(
        (await runner.read_handle(request.job_id)).external_ref
    )
    assert saved.auth_reconciled and saved.secret_version is None


async def test_deadline_no_version_intent_terminalizes_without_auth(intent):
    """Deadline cancellation crosses the auth barrier without a rotation caller."""
    context, state = intent
    runner, batch, secrets, _, _, _ = context
    state.created_at -= timedelta(seconds=runner.settings.skill2env.max_run_seconds + 1)
    handle = await runner._save(state)
    result = await runner.status(handle)
    assert result.status is RunStatus.FAILED and "deadline" in result.error
    assert not batch.requests and not secrets.payloads
    assert ConversionHandle.model_validate_json(result.external_ref).auth_reconciled


@pytest.mark.parametrize("stop", ["cancel", "release"])
async def test_stopped_intent_deletes_late_credential_and_fences_stale_submit(
    intent, monkeypatch, stop
):
    """Late ensure replies cannot recreate released auth or overwrite terminal state."""
    context, state = intent
    runner, batch, secrets, _, request, spec = context
    entered, resume = asyncio.Event(), asyncio.Event()
    ensure = secrets.ensure_secret

    async def delayed(*args, **kwargs):
        """Create the secret only after the competing stop operation finishes."""
        entered.set()
        await resume.wait()
        return await ensure(*args, **kwargs)

    monkeypatch.setattr(secrets, "ensure_secret", delayed)
    submit = asyncio.create_task(runner.submit(spec))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        handle = await runner.read_handle(request.job_id)
        if stop == "cancel":
            stopped = await runner.cancel(handle)
        else:
            state.error = "generation failed before create"
            await runner._save(state)
            await runner.release_auth_rotation(request.job_id)
            stopped = await runner.status(handle)
    finally:
        resume.set()
    with pytest.raises(ValueError, match="credential creation.*stopped"):
        await submit
    expected = RunStatus.CANCELLED if stop == "cancel" else RunStatus.FAILED
    assert stopped.status is expected
    assert secrets.deleted == [state.secret_id, state.secret_id]
    assert not secrets.payloads and not batch.requests
    calls = secrets.ensure_calls
    assert (await runner.submit(spec)).status is expected
    assert secrets.ensure_calls == calls
    current = await runner.read_handle(request.job_id)
    assert current.status is expected
    saved = ConversionHandle.model_validate_json(current.external_ref)
    assert saved.auth_reconciled and saved.secret_version is None


async def test_cancel_marker_after_ensure_keeps_version_for_reconciliation(
    intent, monkeypatch
):
    """Cancellation before release retains a fresh version for reconciliation."""
    context, _ = intent
    runner, batch, secrets, named, request, spec = context
    ensure = secrets.ensure_secret

    async def cancelled(*args, **kwargs):
        """Cancel after provider creation without completing the release operation."""
        version = await ensure(*args, **kwargs)
        await named.write(
            object_name(request.job_id, "control", "cancel-requested.json"), b"{}"
        )
        return version

    monkeypatch.setattr(secrets, "ensure_secret", cancelled)
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    assert state.secret_version and not state.auth_reconciled
    assert state.secret_id in secrets.payloads and not batch.requests
    await runner.release_auth_rotation(request.job_id)
    assert (await runner.status(handle)).status is RunStatus.CANCELLED
    assert not secrets.payloads


@pytest.mark.parametrize("failure", ["delete", "marker"])
async def test_no_version_release_retries_until_deletion_ack(
    intent, monkeypatch, failure
):
    """A reconciled journal alone cannot terminalize before deletion acknowledgement."""
    context, state = intent
    runner, _, secrets, named, request, spec = context
    await runner._ensure_auth(state, spec.credential.env["CODEX_AUTH_JSON"])
    delete, write = secrets.delete_secret, named.write
    attempts = 0

    async def failing_delete(secret_id):
        """Lose the first delete request while preserving its unacknowledged secret."""
        nonlocal attempts
        attempts += 1
        if failure == "delete" and attempts == 1:
            raise OSError("delete unavailable")
        await delete(secret_id)

    async def failing_write(name, payload):
        """Lose only the first completed-deletion marker acknowledgement."""
        if failure == "marker" and name.endswith("auth-deleted.json") and attempts == 1:
            raise OSError("marker unavailable")
        await write(name, payload)

    monkeypatch.setattr(secrets, "delete_secret", failing_delete)
    monkeypatch.setattr(named, "write", failing_write)
    handle = await runner.read_handle(request.job_id)
    with pytest.raises(OSError, match=f"{failure} unavailable"):
        await runner.cancel(handle)
    state = ConversionHandle.model_validate_json(
        (await runner.read_handle(request.job_id)).external_ref
    )
    assert state.auth_reconciled and state.secret_version is None
    assert (await runner.status(handle)).status is RunStatus.CANCELLED
    assert not secrets.payloads and attempts == 2
    assert await named.exists(
        object_name(request.job_id, "control", "auth-deleted.json")
    )


@pytest.mark.parametrize("failure", ["delete", "marker"])
async def test_reconciled_version_retries_release_without_api_rotation(
    intent, monkeypatch, failure
):
    """Status retries reconciled release when the API rotation caller returns None."""
    context, state = intent
    runner, _, secrets, named, request, spec = context
    await runner._ensure_auth(state, spec.credential.env["CODEX_AUTH_JSON"])
    state.error = "generation failed before create"
    handle = await runner._save(state)
    delete, write = secrets.delete_secret, named.write
    attempts = 0

    async def failing_delete(secret_id):
        """Interrupt the first provider delete after reconciliation is journaled."""
        nonlocal attempts
        attempts += 1
        if failure == "delete" and attempts == 1:
            raise OSError("delete unavailable")
        await delete(secret_id)

    async def failing_write(name, payload):
        """Interrupt the first deletion acknowledgement while preserving the version."""
        if failure == "marker" and name.endswith("auth-deleted.json") and attempts == 1:
            raise OSError("marker unavailable")
        await write(name, payload)

    monkeypatch.setattr(secrets, "delete_secret", failing_delete)
    monkeypatch.setattr(named, "write", failing_write)
    with pytest.raises(OSError, match=f"{failure} unavailable"):
        await runner.release_auth_rotation(request.job_id)
    assert await runner.read_auth_rotation(request.job_id) is None
    state = ConversionHandle.model_validate_json(
        (await runner.read_handle(request.job_id)).external_ref
    )
    assert state.auth_reconciled and state.secret_version is not None
    result = await runner.status(handle)
    assert result.status is RunStatus.FAILED
    assert not secrets.payloads and attempts == 2
    state = ConversionHandle.model_validate_json(result.external_ref)
    assert state.auth_reconciled and state.secret_version is None
    assert await named.exists(
        object_name(request.job_id, "control", "auth-deleted.json")
    )
