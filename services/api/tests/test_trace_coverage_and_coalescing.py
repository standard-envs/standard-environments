"""Malformed coverage stays serializable and concurrent readers share cache fills."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_observability_schema import wire_app  # noqa: F401

from ge_api.db.tables import TrialMetricProjection
from ge_api.routers import observability
from ge_api.services import trace_metrics


@pytest.mark.parametrize("value", [None, {}, -1, False, 1.5, "2"])
def test_malformed_coverage_remains_a_valid_trace_response(
    wire_app,  # noqa: F811
    monkeypatch,
    value,
):
    """Untrusted counter types cannot cause response validation failures."""
    projection = trace_metrics.compact_trajectory(
        {
            "steps": [],
            "extra": {
                "_ge_retained_metrics": {
                    "total_trajectories": value,
                    "observed_trajectories": value,
                }
            },
        }
    )
    monkeypatch.setattr(
        observability.trace_metrics,
        "read_metrics",
        AsyncMock(
            return_value={
                "state": "available",
                "revision": "revision",
                "projection": projection,
            },
        ),
    )
    with TestClient(wire_app) as client:
        response = client.get(f"/observability/trials/{uuid4()}/trace-metrics")
    assert response.status_code == 200, response.text
    counts = response.json()["projection"]["metrics"]["steps"]
    assert counts["covered"] == counts["eligible"] == 1


@pytest.mark.parametrize(
    "total,observed,eligible,covered",
    [(2, 1, 2, 1), (2, 0, 2, 0), (0, 0, 0, 0), (2, None, 2, 1), (None, 3, 1, 1)],
)
def test_coverage_preserves_partial_counts_and_caps_observed(
    total, observed, eligible, covered
):
    """Valid partial coverage remains missing rather than becoming a measured zero."""
    result = trace_metrics.compact_trajectory(
        {
            "steps": [],
            "extra": {
                "_ge_retained_metrics": {
                    "total_trajectories": total,
                    "observed_trajectories": observed,
                }
            },
        }
    )
    counts = result["metrics"]["steps"]
    assert (counts["eligible"], counts["covered"]) == (eligible, covered)
    assert counts["value"] == (0 if eligible == covered else None)
    assert result["trace_status"] == (
        "available" if eligible == covered else "unavailable"
    )


@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_concurrent_completed_reads_reuse_committed_cache(
    monkeypatch, cancel_waiter
):
    """Waiting readers share committed metrics; cancellation releases their lock."""
    monkeypatch.setattr(
        trace_metrics, "_TRACE_READ_LOCKS", tuple(asyncio.Lock() for _ in range(64))
    )
    monkeypatch.setattr(trace_metrics, "METRIC_SLOTS", asyncio.Semaphore(2))
    trial_id = uuid4()
    trial = SimpleNamespace(harbor_payload={}, finished_at=datetime.now(UTC))
    authorized = AsyncMock(return_value=(trial, SimpleNamespace()))
    monkeypatch.setattr(trace_metrics, "authorized_trial", authorized)
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "revision")
    entered, release = asyncio.Event(), asyncio.Event()
    projection = {"trace_status": "available", "trace_steps": []}
    committed = {}

    async def extract(*_):
        """Hold the first cold read while the other requests queue behind it."""
        entered.set()
        await release.wait()
        return trace_metrics.MetricsExtraction(projection)

    extractor = AsyncMock(side_effect=extract)
    monkeypatch.setattr(trace_metrics, "extract_async", extractor)
    resolved = AsyncMock()
    monkeypatch.setattr(
        trace_metrics, "resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )

    async def store(session, trial_id, revision, document):
        """Writes become visible to other sessions only when the writer commits."""
        session.pending = TrialMetricProjection(
            trial_id=trial_id,
            source_revision=revision,
            extractor_version=trace_metrics.EXTRACTOR_VERSION,
            document=document,
        )

    monkeypatch.setattr(trace_metrics, "store_metrics", store)

    def reader_session():
        """Expose committed cache writes to independent reader sessions."""
        session = AsyncMock()
        session.pending = None

        async def commit():
            """Publish the pending cache entry as a completed database transaction."""
            committed[trial_id] = session.pending

        session.commit.side_effect = commit
        session.scalar.side_effect = lambda *_: committed.get(trial_id)
        return session

    sessions = [reader_session() for _ in range(3)]
    tasks = [
        asyncio.create_task(
            trace_metrics.read_metrics(session, None, trial_id, None, None, None)
        )
        for session in sessions
    ]
    await entered.wait()
    await asyncio.sleep(0)
    assert extractor.await_count == 1
    if cancel_waiter:
        tasks[1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[1]
    release.set()
    results = await asyncio.gather(*(task for task in tasks if not task.cancelled()))
    assert all(result["projection"] == projection for result in results)
    assert extractor.await_count == 1
    sessions[0].commit.assert_awaited_once()
    assert not trace_metrics._TRACE_READ_LOCKS[trial_id.int % 64].locked()
    assert authorized.await_count == (3 if cancel_waiter else 4)


@pytest.mark.parametrize("cancel_read", [False, True])
async def test_artifact_closes_when_second_session_close_is_interrupted(
    monkeypatch, cancel_read
):
    """Artifacts and admission locks are released if the post-resolution close fails."""
    monkeypatch.setattr(
        trace_metrics, "_TRACE_READ_LOCKS", tuple(asyncio.Lock() for _ in range(64))
    )
    monkeypatch.setattr(trace_metrics, "METRIC_SLOTS", asyncio.Semaphore(1))
    trial_id = uuid4()
    trial = SimpleNamespace(harbor_payload={}, finished_at=datetime.now(UTC))
    monkeypatch.setattr(
        trace_metrics,
        "authorized_trial",
        AsyncMock(return_value=(trial, SimpleNamespace())),
    )
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "revision")
    resolved = AsyncMock()
    monkeypatch.setattr(
        trace_metrics, "resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )
    extractor = AsyncMock()
    monkeypatch.setattr(trace_metrics, "extract_async", extractor)
    session = AsyncMock()
    session.scalar.return_value = None
    closing = asyncio.Event()

    async def close():
        """Interrupt only the close after artifact ownership has transferred."""
        if session.close.await_count == 2:
            closing.set()
            if cancel_read:
                await asyncio.Event().wait()
            raise RuntimeError("session close failed")

    session.close.side_effect = close
    task = asyncio.create_task(
        trace_metrics.read_metrics(session, None, trial_id, None, None, None)
    )
    await asyncio.wait_for(closing.wait(), timeout=1)
    if cancel_read:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel_read else RuntimeError):
        await task
    resolved.aclose.assert_awaited_once()
    extractor.assert_not_awaited()
    assert not trace_metrics._TRACE_READ_LOCKS[trial_id.int % 64].locked()
    assert not trace_metrics.METRIC_SLOTS.locked()
