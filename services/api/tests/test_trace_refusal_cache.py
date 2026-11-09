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
        return_value=trace_metrics.MetricsExtraction(
            {"trace_status": "unavailable", "trace_steps": []}
            if outcome == "partial"
            else None
        ),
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


@pytest.mark.parametrize(
    "kind", ["size", "structure", "malformed", "nonobject", "partial"]
)
async def test_permanent_reader_refusal_is_cached_with_source_identity(
    client, session, users, tmp_path, monkeypatch, kind
):
    """Real bounded reads cache sealed refusals and retain readable sibling coverage."""
    import json
    from pathlib import Path

    from ge_api.services import trial_artifacts

    task = await _task(
        session, name="reader-refusal", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial.agent_name = "codex"
    root = Path(trial.trial_uri.removeprefix("file://"))
    payload = {"steps": [{"source": "agent"}]}
    artifact = root / "agent/trajectory.json"
    if kind == "partial":
        trial.harbor_payload = {
            "step_results": [{"step_name": n} for n in ("good", "bad")]
        }
        artifact = root / "steps/bad/agent/trajectory.json"
        artifact.parent.mkdir(parents=True)
        good = root / "steps/good/agent/trajectory.json"
        good.parent.mkdir(parents=True)
        good.write_text(json.dumps(payload))
    raw = (
        "{"
        if kind in {"malformed", "partial"}
        else "[]"
        if kind == "nonobject"
        else json.dumps(payload)
    )
    artifact.write_text(raw)
    if kind == "size":
        monkeypatch.setattr(trial_artifacts, "MAX_AUTHORITATIVE_BYTES", len(raw) - 1)
    if kind == "structure":
        monkeypatch.setattr(trial_artifacts, "MAX_TRAJECTORY_STRUCTURE", 1)
    await session.flush()
    resolver = AsyncMock(wraps=trace_metrics.resolve_trial_artifacts)
    monkeypatch.setattr(trace_metrics, "resolve_trial_artifacts", resolver)
    url = f"/observability/trials/{trial.trial_id}/trace-metrics"
    for _ in range(2):
        response = await client.get(url, headers=as_user(RUNNER))
        assert response.status_code == 200, response.text
        body = response.json()
        if kind == "partial":
            assert body["projection"]["trace_status"] == "unavailable"
            assert body["projection"]["step_metrics"] == {
                "good": {"turns": 1, "tool_calls": 0}
            }
            assert body["projection"]["metrics"]["steps"]["covered"] == 1
            assert body["projection"]["metrics"]["steps"]["eligible"] == 2
        else:
            assert body["state"] == "unavailable"
            assert body["reason"] == "projection_limit"
    assert resolver.await_count == 1
    assert artifact.read_text() == raw
    trial.harbor_payload = {**trial.harbor_payload, "changed": True}
    await session.flush()
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 200
    assert resolver.await_count == 2
    assert (await client.get(url, headers=as_user(STRANGER))).status_code == 404
    job = await session.get(JobSubmission, trial.job_id)
    job.purged_at = datetime.now(UTC)
    await session.flush()
    assert (await client.get(url, headers=as_user(RUNNER))).status_code == 404
    assert resolver.await_count == 2


async def test_a_step_that_started_no_agent_owes_no_transcript(
    client, session, users, tmp_path, monkeypatch
):
    """Harbor leaves a skipped step's agent/ empty, which is no gap in the trace."""
    import json
    from pathlib import Path

    task = await _task(
        session, name="skipped-step-trace", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial.agent_name = "codex"
    root = Path(trial.trial_uri.removeprefix("file://"))
    trial.harbor_payload = {
        "step_results": [
            {"step_name": "call_01", "agent_result": {"n_input_tokens": 9}},
            {"step_name": "report", "agent_result": None, "agent_skipped": True},
        ]
    }
    ran = root / "steps/call_01/agent/trajectory.json"
    ran.parent.mkdir(parents=True)
    ran.write_text(json.dumps({"steps": [{"source": "agent"}]}))
    (root / "steps/report/agent").mkdir(parents=True)
    await session.flush()
    resolver = AsyncMock(wraps=trace_metrics.resolve_trial_artifacts)
    monkeypatch.setattr(trace_metrics, "resolve_trial_artifacts", resolver)
    url = f"/observability/trials/{trial.trial_id}/trace-metrics"
    for _ in range(2):
        response = await client.get(url, headers=as_user(RUNNER))
        assert response.status_code == 200, response.text
        projection = response.json()["projection"]
        assert projection["trace_status"] == "available"
        assert projection["metrics"]["steps"]["eligible"] == 1
    assert resolver.await_count == 1


@pytest.mark.parametrize("kind", ["missing", "io", "busy", "mixed_missing"])
async def test_real_retryable_reader_outcomes_are_not_cached(
    client, session, users, tmp_path, monkeypatch, kind
):
    """Absent, busy and transient reads retry even beside a malformed sealed source."""
    import json
    from pathlib import Path
    from unittest.mock import Mock

    from ge_api.services import trial_artifacts

    task = await _task(session, name="reader-retry", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial.agent_name = "codex"
    root = Path(trial.trial_uri.removeprefix("file://"))
    if kind == "missing":
        (root / "agent/trajectory.json").unlink()
    elif kind == "io":
        monkeypatch.setattr(
            trial_artifacts._LocalFile,
            "read_exact",
            Mock(side_effect=OSError("temporary")),
        )
    elif kind == "busy":
        monkeypatch.setattr(
            trial_artifacts,
            "_TRAJECTORY_READ_SLOTS",
            Mock(acquire=Mock(return_value=False)),
        )
    else:
        trial.harbor_payload = {
            "step_results": [{"step_name": n} for n in ("good", "bad", "missing")]
        }
        for name, raw in [
            ("good", json.dumps({"steps": [{"source": "agent"}]})),
            ("bad", "{"),
        ]:
            artifact = root / "steps" / name / "agent/trajectory.json"
            artifact.parent.mkdir(parents=True)
            artifact.write_text(raw)
    await session.flush()
    resolver = AsyncMock(wraps=trace_metrics.resolve_trial_artifacts)
    monkeypatch.setattr(trace_metrics, "resolve_trial_artifacts", resolver)
    for _ in range(2):
        response = await client.get(
            f"/observability/trials/{trial.trial_id}/trace-metrics",
            headers=as_user(RUNNER),
        )
        assert response.status_code == 200, response.text
        if kind == "mixed_missing":
            assert response.json()["projection"]["step_metrics"]["good"]["turns"] == 1
            assert response.json()["projection"]["metrics"]["steps"]["covered"] == 1
            assert response.json()["projection"]["metrics"]["steps"]["eligible"] == 3
        else:
            assert response.json()["state"] == "unavailable"
    assert resolver.await_count == 2
    assert await session.get(TrialMetricProjection, trial.trial_id) is None
