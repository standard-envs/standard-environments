"""Chart projection limits refuse oversized evidence without partial counts."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.db.tables import TrialMetricProjection
from ge_api.services import trace_metrics
from ge_api.services.trace_tool_metrics import (
    MAX_TOOL_MAP_ENTRIES,
    TraceProjectionLimitExceeded,
)


@pytest.mark.parametrize("inner", [False, True])
# Python recognizes each test's first body string below as its docstring.
def test_four_megabyte_tool_key_is_refused(inner):
    """Outer and code-mode tool names cannot become oversized JSONB keys."""
    name = "a" * (4 * 1024 * 1024)
    call = (
        {"function_name": "exec", "arguments": {"input": f"tools.{name}()"}}
        if inner
        else {"function_name": name}
    )
    with pytest.raises(TraceProjectionLimitExceeded):
        trace_metrics.compact_trajectory(
            {"steps": [{"source": "agent", "tool_calls": [call]}]}
        )


@pytest.mark.parametrize("field", ["tools", "inner_tools", "commands", "step_metrics"])
def test_projection_map_entry_limit(field):
    """No chart map silently drops excess keys or returns plausible partial counts."""
    document = {
        "trace_status": "available",
        field: {str(i): 1 for i in range(MAX_TOOL_MAP_ENTRIES + 1)},
    }
    with pytest.raises(TraceProjectionLimitExceeded):
        trace_metrics.check_projection_limits(document)


def test_extractor_refuses_too_many_distinct_tools():
    """The live counter stops at its map budget before building a projection."""
    calls = [{"function_name": f"tool_{i}"} for i in range(MAX_TOOL_MAP_ENTRIES + 1)]
    with pytest.raises(TraceProjectionLimitExceeded):
        trace_metrics.compact_trajectory(
            {"steps": [{"source": "agent", "tool_calls": calls}]}
        )


def test_a_projections_size_is_measured_in_one_step(monkeypatch):
    """The piece-by-piece encoder held the event loop for seconds on 2026-12-24."""
    slow = Mock(side_effect=AssertionError)
    monkeypatch.setattr(json.encoder, "_make_iterencode", slow)
    trace_metrics.check_projection_limits({"tools": {"Bash": 2}})


def test_a_projection_is_refused_one_byte_past_the_limit(monkeypatch):
    """The limit counts the encoded text, separators and quotes included."""
    document = {"tools": {"é": 2}, "trace_steps": [1, None, True]}
    size = len(json.dumps(document, ensure_ascii=False).encode())
    monkeypatch.setattr(trace_metrics, "MAX_TRACE_PROJECTION_BYTES", size)
    trace_metrics.check_projection_limits(document)
    monkeypatch.setattr(trace_metrics, "MAX_TRACE_PROJECTION_BYTES", size - 1)
    with pytest.raises(TraceProjectionLimitExceeded):
        trace_metrics.check_projection_limits(document)


@pytest.mark.parametrize("characters", [100_000, 300_000])
def test_encoded_projection_byte_limit_counts_utf8_text(characters):
    """Admission counts actual UTF-8 bytes rather than JSON's optional ASCII escapes."""
    document = {"steps": [], "agent": {"model_name": "😀" * characters}}
    if characters * 4 > trace_metrics.MAX_TRACE_PROJECTION_BYTES:
        with pytest.raises(TraceProjectionLimitExceeded):
            trace_metrics.compact_trajectory(document)
    else:
        result = trace_metrics.compact_trajectory(document)
        assert result["trace_metadata"]["model"] == document["agent"]["model_name"]


@pytest.mark.parametrize(
    "document",
    [
        None,
        [],
        {"trace_status": "available", "tools": {"é" * 129: 1}},
        {"trace_status": "available", "tools": {"x" * (4 * 1024 * 1024): 1}},
        {
            "trace_status": "available",
            "unknown": "x" * trace_metrics.MAX_TRACE_PROJECTION_BYTES,
        },
    ],
)
async def test_oversized_projection_is_neither_cached_nor_consumed(document):
    """Existing oversized cache rows are misses and new rows never reach SQL writes."""
    trial_id = uuid4()
    cached = TrialMetricProjection(
        trial_id=trial_id,
        source_revision="revision",
        extractor_version=trace_metrics.EXTRACTOR_VERSION,
        document=document,
    )
    assert trace_metrics.current_projection(cached, "revision") is None
    session = AsyncMock()
    with pytest.raises(TraceProjectionLimitExceeded):
        await trace_metrics.store_metrics(session, trial_id, "revision", document)
    session.execute.assert_not_called()


async def test_size_refusal_is_explicit_and_never_cached(monkeypatch):
    """A refused extraction preserves artifacts and returns a reason without metrics."""
    trial = SimpleNamespace(harbor_payload={}, finished_at=None)
    job = SimpleNamespace()
    monkeypatch.setattr(
        trace_metrics, "authorized_trial", AsyncMock(return_value=(trial, job))
    )
    monkeypatch.setattr(trace_metrics, "source_revision", lambda *_: "revision")
    resolved = AsyncMock()
    monkeypatch.setattr(
        trace_metrics, "resolve_trial_artifacts", AsyncMock(return_value=resolved)
    )
    # STA-170's agent-tree lookup reads the tree's agent name, which the mock lacks.
    monkeypatch.setattr(
        trace_metrics, "with_agent_tree", AsyncMock(return_value=(resolved, ()))
    )
    monkeypatch.setattr(
        trace_metrics,
        "extract_async",
        AsyncMock(side_effect=TraceProjectionLimitExceeded("projection_limit")),
    )
    store = AsyncMock()
    monkeypatch.setattr(trace_metrics, "store_metrics", store)
    session = AsyncMock()
    session.scalar.return_value = None
    result = await trace_metrics.read_metrics(session, None, uuid4(), None, None, None)
    assert result == {
        "state": "unavailable",
        "revision": "revision",
        "reason": "projection_limit",
    }
    resolved.aclose.assert_awaited_once()
    store.assert_not_called()
    statement = str(session.scalar.call_args.args[0])
    assert "octet_length" in statement
