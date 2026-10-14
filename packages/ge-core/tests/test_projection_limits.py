"""The 414 projectors carry every message whole: no line, result or step cap (PR 2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_core.claude_code_projection import IncrementalClaudeCodeProjector
from ge_core.codex_exec_projection import IncrementalCodexExecProjector
from ge_core.grok_build_projection import IncrementalGrokBuildProjector

FIXTURES = Path(__file__).parent / "fixtures"
BIG = 3 * 1024 * 1024  # larger than every cap the projectors used to carry


def _lines(name: str) -> list[str]:
    """Lines of a recorded stream fixture."""
    return (FIXTURES / name).read_text().splitlines()


def test_claude_code_tool_result_is_carried_whole() -> None:
    """A 3 MiB result on a recorded stream-json shape shows whole, not as a note."""
    events = [json.loads(line) for line in _lines("claude-code-2.1.190-stream.jsonl")]
    first_use = next(
        e
        for e in events
        if e["type"] == "assistant"
        and any(b.get("type") == "tool_use" for b in e["message"]["content"])
    )
    use_block = next(
        b for b in first_use["message"]["content"] if b["type"] == "tool_use"
    )
    result_event = next(
        e
        for e in events
        if e["type"] == "user"
        and any(
            b.get("type") == "tool_result" and b.get("tool_use_id") == use_block["id"]
            for b in e["message"]["content"]
        )
    )
    block = next(
        b for b in result_event["message"]["content"] if b["type"] == "tool_result"
    )
    block["content"] = "x" * BIG
    block.pop("is_error", None)
    result_event.pop("tool_use_result", None)
    projector = IncrementalClaudeCodeProjector()
    projector.feed_line(json.dumps(first_use))
    steps = projector.feed_line(json.dumps(result_event))
    steps += projector.feed_line(json.dumps({"type": "result", "subtype": "success"}))
    tool_steps = [s for s in steps if s.get("tool_calls")]
    assert tool_steps, steps
    assert tool_steps[0]["observation"]["results"][0]["content"] == "x" * BIG


def test_claude_code_message_and_many_calls_are_carried_whole() -> None:
    """A 3 MiB assistant text and 500 calls in one turn lose nothing."""
    projector = IncrementalClaudeCodeProjector()
    blocks: list[dict] = [{"type": "text", "text": "t" * BIG}]
    blocks += [
        {
            "type": "tool_use",
            "id": f"c{i}",
            "name": "Bash",
            "input": {"command": "x" * 4096},
        }
        for i in range(500)
    ]
    event = {"type": "assistant", "message": {"id": "m1", "content": blocks}}
    projector.feed_line(json.dumps(event))
    steps = projector.feed([], finalize=True).steps
    assert len(steps[0]["message"]) == BIG and len(steps[0]["tool_calls"]) == 500


def test_codex_exec_command_output_and_arguments_are_carried_whole() -> None:
    """A 1 MiB heredoc command and a 3 MiB output both survive on a real item."""
    completed = next(
        json.loads(line)
        for line in _lines("codex-0.150.1-exec-stream.jsonl")
        if '"item.completed"' in line and '"command_execution"' in line
    )
    command = "cat <<'EOF'\n" + "x" * (1024 * 1024) + "\nEOF"
    completed["item"]["command"] = command
    completed["item"]["aggregated_output"] = "y" * BIG
    steps = IncrementalCodexExecProjector().feed_line(json.dumps(completed))
    assert len(steps) == 1
    assert steps[0]["observation"]["results"][0]["content"] == "y" * BIG
    assert steps[0]["tool_calls"][0]["arguments"]["command"] == command


@pytest.mark.parametrize("count", [10_001, 12_000])
def test_codex_exec_has_no_step_count_limit(count: int) -> None:
    """Past the old 10,000-step budget every step is still produced."""
    projector = IncrementalCodexExecProjector()
    item = {"type": "agent_message", "text": "hi"}
    line = json.dumps({"type": "item.completed", "item": item})
    produced = sum(len(projector.feed_line(line)) for _ in range(count))
    assert produced == count


def test_grok_build_plain_line_unknown_event_and_result_are_carried_whole() -> None:
    """A 3 MiB tracing line, unrecognized event and tool output show whole."""
    projector = IncrementalGrokBuildProjector()
    plain = projector.feed(["tracing " + "z" * BIG], finalize=True).steps
    assert plain[0]["message"] == "tracing " + "z" * BIG
    unknown = projector.feed_line(json.dumps({"type": "weird", "data": "q" * BIG}))
    assert "q" * BIG in unknown[0]["message"]
    call = {"type": "tool_call", "toolCallId": "g1", "toolName": "sh"}
    projector.feed_line(json.dumps({**call, "rawInput": "w" * BIG}))
    update = {"type": "tool_call_update", "toolCallId": "g1", "rawOutput": "o" * BIG}
    done = projector.feed_line(json.dumps(update))
    assert done[0]["observation"]["results"][0]["content"] == "o" * BIG
    assert done[0]["tool_calls"][0]["arguments"] == {"raw_arguments": "w" * BIG}
