"""Skill2Env phase retention starts at terminal status, matching ordinary Batch."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_runtime import harness as harness

from ge_core.gcp_batch.client import BatchEvent
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle


@pytest.mark.parametrize("retention", [3600, 7 * 86400])
@pytest.mark.parametrize("expired", [False, True])
async def test_phase_retention_uses_terminal_event(harness, retention, expired):
    """Long phase runtime cannot consume the configured terminal evidence window."""
    runner, batch, _, _, request, spec = harness
    runner.settings.gcpbatch.job_retention_seconds = retention
    handle = await runner.submit(spec)
    state = ConversionHandle.model_validate_json(handle.external_ref)
    batch.set_state(state.batch_name, "SUCCEEDED")
    await runner.release_auth_rotation(request.job_id)
    now = datetime.now(UTC)
    ended = now - timedelta(seconds=retention + 60 if expired else retention // 2)
    batch.jobs[state.batch_name] = replace(
        batch.jobs[state.batch_name],
        create_time=ended - timedelta(hours=20),
        events=(BatchEvent("STATUS_CHANGED", ended, "phase succeeded"),),
    )
    report = await runner.reconcile([], [request.job_id])
    assert report.deleted_jobs == ([state.batch_name] if expired else [])
    assert (state.batch_name in batch.jobs) is not expired
