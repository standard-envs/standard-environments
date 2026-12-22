"""codex exec JSONL (`agent/codex.txt`) -> live ATIF steps (414).

The rollout tree under `agent/sessions/` stays the preferred codex source; this
projector is the `agent/codex.txt` fallback the browser used to re-parse.
"""

from __future__ import annotations

import json
from pathlib import Path

from ge_cli_core.codex_exec_projection import (
    CodexExecProjector,
    IncrementalCodexExecProjector,
)
from ge_cli_core.codex_projection import ProjectionState

FIXTURE = Path(__file__).parent / "fixtures" / "codex-0.150.1-exec-stream.jsonl"


def _completed(item: dict, *, item_id: str = "item_x") -> str:
    return json.dumps(
        {"type": "item.completed", "item": {"id": item_id, **item}},
        separators=(",", ":"),
    )


def test_projection_matches_the_real_exec_stream() -> None:
    projection = CodexExecProjector().project(FIXTURE.read_text().splitlines())
    assert projection.state is ProjectionState.SUPPORTED
    assert projection.agent["name"] == "codex"
    assert projection.agent["extra"] == {"originator": "codex_exec"}

    steps = projection.steps
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))
    # 3 agent messages, 24 MCP calls, 1 command; file_change and the two
    # startup banner lines are bookkeeping, not steps.
    kinds = ["tool" if s.get("tool_calls") else "message" for s in steps]
    assert kinds.count("message") == 3
    assert kinds.count("tool") == 25
    assert steps[0]["message"].startswith("I’ll reconcile the December payroll")
    assert steps[1]["tool_calls"] == [
        {
            "tool_call_id": "item_1",
            "function_name": "filesystem_server.search_files",
            "arguments": {
                "path": "/",
                "pattern": "*December*",
                "recursive": True,
                "max_results": 100,
            },
        }
    ]
    assert steps[1]["observation"]["results"][0]["content"].startswith(
        "No files matching '*December*'"
    )
    failed = next(
        s
        for s in steps
        if s.get("tool_calls")
        and "read_text_file" in s["tool_calls"][0]["function_name"]
    )
    assert failed["observation"]["results"][0]["content"]
    command = next(
        s
        for s in steps
        if s.get("tool_calls")
        and s["tool_calls"][0]["function_name"] == "command_execution"
    )
    assert command["tool_calls"][0]["arguments"]["command"].startswith("/bin/bash -lc")
    assert command["observation"]["results"][0]["content"].startswith("/app\ntotal 32")
    assert all(s["source"] == "agent" for s in steps)
    # `turn.completed` carries the run's own usage.
    assert projection.total_tokens == 656351 + 7335


def test_completed_items_emit_immediately_and_started_items_do_not() -> None:
    projector = IncrementalCodexExecProjector()
    started = json.dumps(
        {
            "type": "item.started",
            "item": {"id": "c1", "type": "command_execution", "command": "ls"},
        }
    )
    assert projector.feed_line(started) == []
    assert not projector.has_pending
    steps = projector.feed_line(
        _completed(
            {
                "type": "command_execution",
                "command": "ls",
                "aggregated_output": "a\n",
                "exit_code": 0,
            },
            item_id="c1",
        )
    )
    assert steps == [
        {
            "step_id": 1,
            "timestamp": None,
            "source": "agent",
            "message": "",
            "tool_calls": [
                {
                    "tool_call_id": "c1",
                    "function_name": "command_execution",
                    "arguments": {"command": "ls"},
                }
            ],
            "observation": {"results": [{"source_call_id": "c1", "content": "a\n"}]},
        }
    ]
    error = json.dumps({"type": "error", "message": "rate limited"})
    assert projector.feed_line(error)[0]["message"] == "Error: rate limited"
    assert (
        projector.feed_line(_completed({"type": "reasoning", "text": "hmm"}))[0][
            "message"
        ]
        == "hmm"
    )
    assert (
        projector.feed_line(
            "WARNING: proceeding, even though we could not create PATH aliases"
        )
        == []
    )
    assert projector.next_step_id == 4


def test_mcp_error_and_missing_results_render_as_text() -> None:
    projector = IncrementalCodexExecProjector()
    errored = projector.feed_line(
        _completed(
            {
                "type": "mcp_tool_call",
                "server": "s",
                "tool": "t",
                "arguments": {},
                "error": {"message": "boom"},
            }
        )
    )
    assert errored[0]["observation"]["results"][0]["content"] == "boom"
    missing = projector.feed_line(
        _completed(
            {"type": "mcp_tool_call", "server": "s", "tool": "t", "arguments": {}}
        )
    )
    assert missing[0]["observation"]["results"][0]["content"] == "[no result recorded]"
