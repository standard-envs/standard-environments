"""Retained evidence pagination, nested provenance and malformed-input behavior."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services.task_qa_tools import QaTools


@pytest.fixture
def evidence(monkeypatch):
    """Use the production tool projection with a controlled retained artifact."""
    turn = SimpleNamespace(evidence=[])
    tools = QaTools(None, None, None, turn, None)

    async def resolve(args):
        """Artifact authorization is covered by the API's scope tests."""
        return object()

    monkeypatch.setattr(tools, "_trial", resolve)
    return tools


@pytest.mark.parametrize("raw", [b"{bad", b"[]", b'{"steps":[null]}', b"\xff"])
async def test_malformed_trajectory_is_unavailable_not_a_score(
    evidence, monkeypatch, raw
):
    """Bad retained data stays explicit and cannot become a successful empty trace."""
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    result = await evidence.trial_file(
        {"trial_id": str(uuid4()), "path": "steps/review/agent/trajectory.json"}
    )
    assert "unavailable" in result
    assert "steps" not in result
    assert result["source"]["basis"] == "retrieved"
    assert result["source"]["bytes"] == len(raw)


async def test_nested_trace_pages_preserve_session_step_and_content(
    evidence, monkeypatch
):
    """An oversized child step remains readable without losing its locator."""
    raw = json.dumps(
        {
            "session_id": "child-session",
            "steps": [
                {"step_id": 8, "source": "agent", "message": "x" * 50000},
                {"step_id": 9, "source": "agent", "message": "finished"},
            ],
        }
    ).encode()
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    args = {
        "trial_id": str(uuid4()),
        "path": "steps/review/agent/child/trajectory.json",
    }
    first = await evidence.trial_file(args)
    assert first["source"]["session_id"] == "child-session"
    assert first["source"]["step_ids"] == [8]
    assert first["steps"][0]["truncated"] is True
    assert first["next_offset"] == 1
    second = await evidence.trial_file({**args, "offset": first["next_offset"]})
    assert second["steps"][0]["step_id"] == 9
    assert second["next_offset"] is None
    full = await evidence.trial_file({**args, "step_index": 0, "text_offset": 48000})
    assert full["content"].endswith('"}')
    assert full["next_offset"] is None
    assert full["source"]["digest"] == first["source"]["digest"]
    assert full["source"]["path"] == args["path"]
