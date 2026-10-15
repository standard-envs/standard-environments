"""Invalid Unicode anywhere in a chart projection produces a bounded refusal."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.db.tables import TrialMetricProjection
from ge_api.services import trace_metrics
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded, bounded_key
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts


@pytest.mark.parametrize("key", ["\ud800", "\udfff", "tool_\ud800_suffix"])
def test_surrogate_tool_keys_are_bounded_refusals(key):
    """JSON's escaped lone surrogates cannot leak a UnicodeEncodeError to the route."""
    with pytest.raises(TraceProjectionLimitExceeded, match="projection_limit"):
        bounded_key(key)


@pytest.mark.parametrize(
    "document",
    [
        {"steps": [{"source": "agent", "tool_calls": [{"function_name": "\ud800"}]}]},
        *[
            {"steps": [], "agent": {field: "\udfff"}}
            for field in ("name", "version", "model_name")
        ],
        {"steps": [], "schema_version": "\ud800"},
    ],
    ids=["tool", "agent-name", "agent-version", "agent-model", "schema-version"],
)
async def test_cold_read_refuses_surrogate_artifact_without_partial_metrics(
    tmp_path, monkeypatch, document
):
    """The reader and extraction worker retain evidence and return no fake counts."""
    trial_id = uuid4()
    agent = tmp_path / "agent"
    agent.mkdir()
    artifact = agent / "trajectory.json"
    raw = json.dumps(document)
    artifact.write_text(raw)
    trial = SimpleNamespace(harbor_payload={}, finished_at=None)
    monkeypatch.setattr(
        trace_metrics,
        "authorized_trial",
        AsyncMock(return_value=(trial, SimpleNamespace())),
    )
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "revision")
    monkeypatch.setattr(
        trace_metrics,
        "resolve_trial_artifacts",
        AsyncMock(
            return_value=ResolvedTrialArtifacts(trial_id, tmp_path, tmp_path, "codex")
        ),
    )
    store = AsyncMock()
    monkeypatch.setattr(trace_metrics, "store_metrics", store)
    session = AsyncMock()
    session.scalar.return_value = None
    result = await trace_metrics.read_metrics(session, None, trial_id, None, None, None)
    assert result == {
        "state": "unavailable",
        "revision": "revision",
        "reason": "projection_limit",
    }
    store.assert_not_called()
    assert artifact.read_text() == raw


@pytest.mark.parametrize(
    "fields",
    [
        {
            "trace_metadata": {
                "schema_version": "ATIF",
                "agent": "\ud800",
                "version": None,
                "model": None,
            }
        },
        {
            "trace_metadata": {
                "schema_version": "ATIF",
                "agent": "codex",
                "version": "\udfff",
                "model": None,
            }
        },
        {
            "trace_metadata": {
                "schema_version": "ATIF",
                "agent": "codex",
                "version": None,
                "model": "\ud800",
            }
        },
        {
            "metrics": {
                "steps": {
                    "value": None,
                    "source": "\ud800",
                    "covered": 0,
                    "eligible": 1,
                }
            }
        },
        {"extra": {"nested": ["\udfff"]}},
    ],
    ids=["agent-name", "agent-version", "agent-model", "metric-source", "nested-value"],
)
async def test_surrogate_projection_cannot_be_cached_or_consumed(fields):
    """All nested strings must be valid UTF-8 before warm use or a cache write."""
    document = {"trace_status": "available", **fields}
    trial_id = uuid4()
    cached = TrialMetricProjection(
        trial_id=trial_id,
        source_revision="revision",
        extractor_version=trace_metrics.EXTRACTOR_VERSION,
        document=document,
    )
    assert trace_metrics.current_projection(cached, "revision") is None
    session = AsyncMock()
    with pytest.raises(TraceProjectionLimitExceeded, match="projection_limit"):
        await trace_metrics.store_metrics(session, trial_id, "revision", document)
    session.execute.assert_not_called()
