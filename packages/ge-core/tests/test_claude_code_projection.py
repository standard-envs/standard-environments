"""claude-code stream-json -> live ATIF steps, checked against the sealed ATIF (414)."""

from __future__ import annotations

import json
from pathlib import Path

from ge_cli_core.claude_code_projection import (
    ClaudeCodeProjector,
    IncrementalClaudeCodeProjector,
)
from ge_cli_core.codex_projection import ProjectionState

FIXTURES = Path(__file__).parent / "fixtures"
STREAM = FIXTURES / "claude-code-2.1.190-stream.jsonl"
SEALED = FIXTURES / "claude-code-2.1.190-trajectory.json"


def _stream_lines() -> list[str]:
    return STREAM.read_text().splitlines()


def _sealed() -> dict:
    return json.loads(SEALED.read_text())


def _envelope(kind: str, message: dict, **extra: object) -> str:
    return json.dumps(
        {"type": kind, "message": message, **extra}, separators=(",", ":")
    )


def test_projection_matches_the_sealed_trajectory_from_the_same_run() -> None:
    projection = ClaudeCodeProjector().project(_stream_lines())
    sealed = _sealed()

    assert projection.state is ProjectionState.SUPPORTED
    assert projection.agent == {
        "name": "claude-code",
        "version": "2.1.190",
        "model_name": "claude-haiku-4-5-20251001",
        "extra": {},
    }
    # The stream tee carries no initial prompt (it arrived on stdin), so the
    # live view has every agent step and the one mid-run user nudge.
    agent_steps = [s for s in projection.steps if s["source"] == "agent"]
    sealed_agent_steps = [s for s in sealed["steps"] if s["source"] == "agent"]
    assert len(agent_steps) == len(sealed_agent_steps) == 24
    assert [s["source"] for s in projection.steps].count("user") == 1
    assert [s["step_id"] for s in projection.steps] == list(
        range(1, len(projection.steps) + 1)
    )
    live_tools = [
        c["function_name"] for s in agent_steps for c in s.get("tool_calls", [])
    ]
    sealed_tools = [
        c["function_name"]
        for s in sealed_agent_steps
        for c in s.get("tool_calls") or []
    ]
    assert live_tools == sealed_tools
    assert all(s["model_name"] == "claude-haiku-4-5-20251001" for s in agent_steps)

    first = agent_steps[0]
    assert first["message"].startswith("I'll help you predict the ranking")
    assert first["reasoning_content"]
    assert first["tool_calls"][0]["function_name"] == "Read"
    assert first["tool_calls"][0]["arguments"]["file_path"]
    assert first["metrics"]["prompt_tokens"] == 22716
    assert first["metrics"]["cached_tokens"] == 0
    # The stream tee carries message-start placeholder usage (`output_tokens`
    # 3), never the final count the session log has; unset beats wrong.
    assert first["metrics"]["completion_tokens"] is None
    results = first["observation"]["results"]
    assert results[0]["source_call_id"] == first["tool_calls"][0]["tool_call_id"]
    assert results[0]["content"]

    errored = next(
        s
        for s in agent_steps
        if any(
            "[error] tool reported failure" in r["content"]
            for r in s["observation"]["results"]
        )
    )
    assert errored["tool_calls"][0]["function_name"] == "Read"

    nudge = next(s for s in projection.steps if s["source"] == "user")
    assert nudge["message"].startswith("[Your previous response had no visible output")
    assert nudge["timestamp"]

    # Totals come from the run's own `result` event, not a re-estimate.
    assert projection.estimated_cost_usd == sealed["final_metrics"]["total_cost_usd"]
    assert projection.total_tokens == (
        sealed["final_metrics"]["total_prompt_tokens"]
        + sealed["final_metrics"]["total_completion_tokens"]
    )


def test_one_assistant_message_id_is_one_step_across_split_envelopes() -> None:
    projector = IncrementalClaudeCodeProjector()
    steps: list[dict] = []
    thinking = _envelope(
        "assistant",
        {
            "id": "msg_1",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "thinking", "thinking": "plan"}],
        },
    )
    tool = _envelope(
        "assistant",
        {
            "id": "msg_1",
            "role": "assistant",
            "model": "m",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "Bash",
                    "input": {"command": "ls"},
                }
            ],
            "usage": {"input_tokens": 5, "output_tokens": 7},
        },
    )
    result = _envelope(
        "user",
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": "a.txt",
                    "is_error": False,
                }
            ],
        },
        timestamp="2026-09-16T10:00:00.000Z",
    )
    next_turn = _envelope(
        "assistant",
        {
            "id": "msg_2",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": "Done."}],
        },
    )
    for line in (thinking, tool):
        steps.extend(projector.feed_line(line))
    assert steps == []  # the turn is still open: its result has not arrived
    assert projector.has_pending
    steps.extend(projector.feed_line(result))
    assert steps == []
    steps.extend(projector.feed_line(next_turn))
    assert [s["step_id"] for s in steps] == [1]
    assert steps[0]["reasoning_content"] == "plan"
    assert steps[0]["tool_calls"] == [
        {
            "tool_call_id": "toolu_1",
            "function_name": "Bash",
            "arguments": {"command": "ls"},
        }
    ]
    assert steps[0]["observation"] == {
        "results": [
            {
                "source_call_id": "toolu_1",
                "content": "a.txt",
                "extra": {"tool_result_is_error": False},
            }
        ]
    }
    assert steps[0]["metrics"] == {
        "prompt_tokens": 5,
        "completion_tokens": None,
        "cached_tokens": 0,
    }
    final = projector.feed([], finalize=True)
    assert [s["message"] for s in final.steps] == ["Done."]
    assert final.steps[0]["step_id"] == 2
    assert not projector.has_pending


def test_bookkeeping_events_produce_no_steps() -> None:
    projector = IncrementalClaudeCodeProjector()
    lines = [
        json.dumps(
            {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 3}
        ),
        json.dumps(
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}
        ),
        json.dumps({"type": "system", "subtype": "task_started", "task_id": "t1"}),
        "not json at all",
    ]
    projection = projector.feed(lines, finalize=True)
    assert projection.steps == []
    assert projector.next_step_id == 1


def test_a_tool_results_is_error_is_kept_as_harbors_error_flag() -> None:
    """Harbor's converter writes `tool_result_is_error`; the preview keeps it too."""
    projector = IncrementalClaudeCodeProjector()
    call = _envelope(
        "assistant",
        {
            "id": "msg_1",
            "role": "assistant",
            "model": "m",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
                {"type": "tool_use", "id": "t2", "name": "Read", "input": {}},
            ],
        },
    )
    result = _envelope(
        "user",
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": "x",
                    "is_error": True,
                },
                {"type": "tool_result", "tool_use_id": "t2", "content": "y"},
            ],
        },
    )
    for line in (call, result):
        projector.feed_line(line)
    (step,) = projector.feed([], finalize=True).steps
    assert step["observation"]["results"] == [
        {
            "source_call_id": "t1",
            "content": step["observation"]["results"][0]["content"],
            "extra": {"tool_result_is_error": True},
        },
        {"source_call_id": "t2", "content": "y"},
    ]


def test_a_call_with_no_result_is_marked_as_a_synthesized_placeholder() -> None:
    """A stream that ends before a tool_result gets the placeholder and a marker."""
    projector = IncrementalClaudeCodeProjector()
    call = _envelope(
        "assistant",
        {
            "id": "msg_1",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}],
        },
    )
    projector.feed_line(call)
    (step,) = projector.feed([], finalize=True).steps
    (result,) = step["observation"]["results"]
    assert result["extra"] == {"tool_result_missing": True}
