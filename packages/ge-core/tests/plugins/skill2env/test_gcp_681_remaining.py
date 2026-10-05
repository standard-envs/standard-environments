"""Interrupted provider operations preserve conversion intent and owner logins."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_runtime import harness as harness

from ge_core.plugins.skill2env.gcp_runner import (
    ConversionHandle,
    Skill2EnvGcpRunner,
    object_name,
)
from ge_core.ports.runner import RunStatus, RuntimeState


def restart(runner):
    """Use another worker with the same durable channels and settings."""
    return Skill2EnvGcpRunner(
        runner.settings,
        runner._clients,
        code=runner._code,
        admit_phase=runner._admit_phase,
    )


async def completed(harness):
    """Write the runtime's actual bound receipt for a stopped generation VM."""
    runner, batch, _, named, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await named.write(
        object_name(request.job_id, "generation", "done.json"),
        json.dumps({"job_id": str(request.job_id), "phase": "generation"}).encode(),
    )
    return handle, state


async def test_deleted_login_marker_failure_recovers_without_rereading(harness):
    """A lost deletion acknowledgement cannot cause another login read."""
    runner, _, secrets, named, request, _ = harness
    handle, _ = await completed(harness)
    write = named.write

    async def fail_deleted(name, payload):
        """Lose only the deletion acknowledgement after the provider succeeds."""
        if name.endswith("auth-deleted.json"):
            raise OSError("marker unavailable")
        await write(name, payload)

    named.write = fail_deleted
    with pytest.raises(OSError, match="marker unavailable"):
        await runner.release_auth_rotation(request.job_id)
    assert not secrets.payloads
    secrets.read_secret_version = AsyncMock(
        side_effect=AssertionError("deleted login read")
    )
    named.write = write
    resumed = restart(runner)
    assert await resumed.read_auth_rotation(request.job_id) is None
    await resumed.release_auth_rotation(request.job_id)
    current = await resumed.status(handle)
    assert (
        ConversionHandle.model_validate_json(current.external_ref).phase == "validation"
    )
    secrets.read_secret_version.assert_not_called()


@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_missing_completed_job_uses_bound_receipt(harness, phase):
    """Provider retention cannot cause completed creators or validators to rerun."""
    runner, batch, _, named, request, _ = harness
    handle, state = await completed(harness)
    await runner.release_auth_rotation(request.job_id)
    if phase == "validation":
        handle = await runner.status(handle)
        state = ConversionHandle.model_validate_json(handle.external_ref)
        await named.write(
            object_name(request.job_id, phase, "done.json"),
            json.dumps({"job_id": str(request.job_id), "phase": phase}).encode(),
        )
    del batch.jobs[state.batch_name]
    current = await restart(runner).status(handle)
    assert len(batch.requests) == 2
    assert current.status is (
        RunStatus.SUCCEEDED if phase == "validation" else RunStatus.RUNNING
    )
    assert (
        ConversionHandle.model_validate_json(current.external_ref).phase == "validation"
    )


async def test_expired_generation_cannot_launch_validation(harness):
    """A terminal generation does not bypass the conversion deadline."""
    runner, batch, _, _, request, _ = harness
    handle, state = await completed(harness)
    await runner.release_auth_rotation(request.job_id)
    state.created_at = datetime.now(UTC) - timedelta(
        seconds=runner.settings.skill2env.max_run_seconds + 1
    )
    await runner._save(state)
    current = await restart(runner).status(handle)
    assert current.status is RunStatus.FAILED
    assert "deadline" in current.error
    assert len(batch.requests) == 1


@pytest.mark.parametrize("terminal", ["FAILED", "CANCELLED"])
async def test_failed_generation_preserves_rotation_until_reconciled(harness, terminal):
    """Failure cannot delete a refreshed owner login before vault reconciliation."""
    runner, batch, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, terminal)
    current = await runner.status(handle)
    assert current.status is RunStatus.RUNNING
    with pytest.raises(RuntimeError, match="reconcil"):
        await runner.discard_secrets(request.job_id)
    await runner.reconcile([], [request.job_id])
    assert state.secret_id in secrets.payloads
    await runner.release_auth_rotation(request.job_id)
    current = await restart(runner).status(handle)
    assert current.status is (
        RunStatus.FAILED if terminal == "FAILED" else RunStatus.CANCELLED
    )
    assert not secrets.payloads and len(batch.requests) == 1


async def test_stale_poll_cannot_erase_cancellation_intent(harness):
    """A stale handle write cannot undo cancellation after the writer crashes."""
    runner, batch, _, named, request, spec = harness
    handle = await runner.submit(spec)
    stale = ConversionHandle.model_validate_json(handle.external_ref)
    batch.cancel_job = AsyncMock(side_effect=OSError("worker stopped"))
    with pytest.raises(OSError, match="worker stopped"):
        await runner.cancel(handle)
    await restart(runner)._save(stale)
    saved = await restart(runner).read_handle(request.job_id)
    assert ConversionHandle.model_validate_json(saved.external_ref).cancel_requested


async def test_runtime_probe_uses_persisted_provider_location(harness):
    """A deployment move cannot hide an existing VM from secret cleanup."""
    runner, _, secrets, _, request, spec = harness
    handle = await runner.submit(spec)
    runner.settings.gcpbatch.project = "new-project"
    runner.settings.gcpbatch.region = "new-region"
    resumed = restart(runner)
    assert (
        await resumed.runtime_state(request.job_id, handle.external_ref)
        is RuntimeState.ACTIVE
    )
    with pytest.raises(RuntimeError, match="active"):
        await resumed.discard_secrets(request.job_id)
    assert secrets.payloads


@pytest.mark.parametrize("label", [None, "not-a-uuid"])
async def test_malformed_managed_owner_is_reported(harness, label):
    """Managed VMs with unusable ownership labels stay visible as foreign jobs."""
    runner, batch, _, _, _, spec = harness
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    view = batch.jobs[state.batch_name]
    labels = dict(view.labels)
    labels.pop("ge-job-id")
    if label is not None:
        labels["ge-job-id"] = label
    batch.jobs[state.batch_name] = replace(view, labels=labels)
    report = await runner.reconcile([], [])
    assert report.foreign_jobs == [state.batch_name]
    assert state.batch_name in batch.jobs


@pytest.mark.parametrize("host", [None, "us-west1-docker.pkg.dev"])
async def test_codex_registry_is_admitted_before_writes(harness, host):
    """Private child images require the exact configured registry login host."""
    runner, batch, secrets, named, _, spec = harness
    runner.settings.skill2env.codex_image = (
        "us-east1-docker.pkg.dev/p/ge/codex@sha256:" + "a" * 64
    )
    runner.settings.gcpbatch.registry_host = host
    with pytest.raises(ValueError, match="Codex.*registry host"):
        await runner.submit(spec)
    assert not batch.requests and not secrets.payloads
    assert [name async for name in named.names("", limit=10)] == []
