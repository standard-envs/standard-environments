"""Invalid Unicode in retained tool names produces a bounded chart refusal."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_api.services import trace_metrics
from ge_api.services.trace_tool_metrics import TraceProjectionLimitExceeded, bounded_key
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts


@pytest.mark.parametrize("key", ["\ud800", "\udfff", "tool_\ud800_suffix"])
def test_surrogate_tool_keys_are_bounded_refusals(key):
    """JSON's escaped lone surrogates cannot leak a UnicodeEncodeError to the route."""
    with pytest.raises(TraceProjectionLimitExceeded, match="projection_limit"):
        bounded_key(key)


async def test_cold_read_refuses_surrogate_artifact_without_partial_metrics(
    tmp_path, monkeypatch
):
    """The reader and extraction worker retain evidence and return no fake counts."""
    trial_id = uuid4()
    agent = tmp_path / "agent"
    agent.mkdir()
    artifact = agent / "trajectory.json"
    raw = json.dumps(
        {
            "steps": [{"source": "agent", "tool_calls": [{"function_name": "\ud800"}]}],
        }
    )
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
