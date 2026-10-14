"""Terminal projection refusals avoid repeated artifact reads without hiding changes."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import JobSubmission, TrialMetricProjection
from ge_api.services import trace_metrics
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("invalidate", ["source", "extractor"])
async def test_completed_refusal_is_cached_and_rechecked(
    client, session, users, tmp_path, monkeypatch, invalidate
):
    """Refusal markers obey source, version, visibility, and purge boundaries."""
    task = await _task(session, name="refusal-cache", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id, job_id = trial.trial_id, trial.job_id
    await session.flush()
    extractor = AsyncMock(side_effect=TraceProjectionLimitExceeded("projection_limit"))
    resolved = AsyncMock()
    resolver = AsyncMock(return_value=resolved)
    monkeypatch.setattr(trace_metrics, "extract_async", extractor)
    monkeypatch.setattr(trace_metrics, "resolve_trial_artifacts", resolver)
    url = f"/observability/trials/{trial_id}/trace-metrics"
    for _ in range(2):
        response = await client.get(url, headers=as_user(RUNNER))
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "unavailable"
        assert response.json()["reason"] == "projection_limit"
        assert "projection" not in response.json()
    assert extractor.await_count == resolver.await_count == 1
    cached = await session.get(TrialMetricProjection, trial_id, populate_existing=True)
    assert cached.document == {"state": "unavailable", "reason": "projection_limit"}
    assert trace_metrics.current_projection(cached, cached.source_revision) is None
    if invalidate == "source":
        trial.harbor_payload = {"source_changed": True}
    else:
        cached.extractor_version -= 1
    await session.flush()
    response = await client.get(url, headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["reason"] == "projection_limit"
    assert extractor.await_count == resolver.await_count == 2
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404
    job = await session.get(JobSubmission, job_id)
    job.purged_at = datetime.now(UTC)
    await session.flush()
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 404
    assert extractor.await_count == resolver.await_count == 2


@pytest.mark.parametrize("outcome", ["running_limit", "missing", "partial"])
async def test_nonterminal_trace_outcomes_still_retry(
    client, session, users, tmp_path, monkeypatch, outcome
):
    """Running refusals, missing files, and partial evidence remain retryable."""
    task = await _task(session, name="retry-cache", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = None if outcome == "running_limit" else datetime.now(UTC)
    trial_id = trial.trial_id
    await session.flush()
    extractor = AsyncMock(
        return_value={"trace_status": "unavailable", "trace_steps": []}
        if outcome == "partial"
        else None,
        side_effect=TraceProjectionLimitExceeded("projection_limit")
        if outcome == "running_limit"
        else None,
    )
    monkeypatch.setattr(trace_metrics, "extract_async", extractor)
    monkeypatch.setattr(
        trace_metrics, "resolve_trial_artifacts", AsyncMock(return_value=AsyncMock())
    )
    for _ in range(2):
        response = await client.get(
            f"/observability/trials/{trial_id}/trace-metrics", headers=as_user(RUNNER)
        )
        assert response.status_code == 200, response.text
    assert extractor.await_count == 2
    assert await session.get(TrialMetricProjection, trial_id) is None


@pytest.mark.parametrize("purge", [False, True])
async def test_refusal_during_source_change_is_not_cached(
    client, session, users, tmp_path, monkeypatch, purge
):
    """Refusal writes require fresh source identity and authorization."""
    task = await _task(session, name="refusal-race", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id, job_id = trial.trial_id, trial.job_id
    await session.flush()

    async def extract(*_):
        """Change source identity or purge visibility while artifact extraction runs."""
        if purge:
            job = await session.get(JobSubmission, job_id)
            job.purged_at = datetime.now(UTC)
        else:
            trial.harbor_payload = {"changed": True}
        await session.flush()
        raise TraceProjectionLimitExceeded("projection_limit")

    monkeypatch.setattr(trace_metrics, "extract_async", extract)
    response = await client.get(
        f"/observability/trials/{trial_id}/trace-metrics", headers=as_user(RUNNER)
    )
    assert response.status_code == (404 if purge else 200), response.text
    if not purge:
        assert response.json()["state"] == "pending"
    assert await session.get(TrialMetricProjection, trial_id) is None
