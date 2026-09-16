"""The three 414 projectors honour the shared line, result, and step budgets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_core import (
    claude_code_projection,
    codex_exec_projection,
    codex_projection,
    grok_build_projection,
)
from ge_core.claude_code_projection import IncrementalClaudeCodeProjector
from ge_core.codex_exec_projection import IncrementalCodexExecProjector
from ge_core.codex_projection import TailLimitError
from ge_core.grok_build_projection import IncrementalGrokBuildProjector

FIXTURES = Path(__file__).parent / "fixtures"
CASES = [
    pytest.param(
        IncrementalClaudeCodeProjector,
        claude_code_projection,
        "claude-code-2.1.190-stream.jsonl",
        id="claude-code",
    ),
    pytest.param(
        IncrementalCodexExecProjector,
        codex_exec_projection,
        "codex-0.150.1-exec-stream.jsonl",
        id="codex-exec",
    ),
    pytest.param(
        IncrementalGrokBuildProjector,
        grok_build_projection,
        "grok-build-1.0.13-stream.txt",
        id="grok-build",
    ),
]


@pytest.mark.parametrize(("projector_cls", "module", "fixture"), CASES)
def test_projection_refuses_a_line_beyond_the_supported_size(
    monkeypatch, projector_cls, module, fixture
) -> None:
    monkeypatch.setattr(module, "MAX_SUPPORTED_OVERSIZED_LINE_BYTES", 16)
    projector = projector_cls(native_line_limit=8)
    with pytest.raises(TailLimitError, match="line limit"):
        projector.feed_line('{"type":"x"}' + "y" * 16)


@pytest.mark.parametrize(("projector_cls", "module", "fixture"), CASES)
def test_projection_refuses_more_steps_than_the_preview_budget(
    monkeypatch, projector_cls, module, fixture
) -> None:
    monkeypatch.setattr(module, "MAX_PREVIEW_STEPS", 2)
    lines = (FIXTURES / fixture).read_text().splitlines()
    with pytest.raises(TailLimitError, match="step limit"):
        projector_cls().feed(lines, finalize=True)


def test_claude_code_oversized_tool_result_is_omitted_and_the_call_kept() -> None:
    lines = (FIXTURES / "claude-code-2.1.190-stream.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in lines]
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
    result_block = next(
        b for b in result_event["message"]["content"] if b["type"] == "tool_result"
    )
    result_block["content"] = "x" * 4096
    oversized = json.dumps(result_event)
    projector = IncrementalClaudeCodeProjector(native_line_limit=1024)
    projector.feed_line(json.dumps(first_use))
    steps = projector.feed_line(oversized)
    steps += projector.feed_line(json.dumps({"type": "result", "subtype": "success"}))
    tool_steps = [s for s in steps if s.get("tool_calls")]
    assert tool_steps, steps
    observation = tool_steps[0]["observation"]["results"][0]["content"]
    assert observation.startswith("[Tool result omitted from live preview")
    assert "x" * 64 not in observation


def test_codex_exec_oversized_command_output_is_omitted_and_the_call_kept() -> None:
    lines = (FIXTURES / "codex-0.150.1-exec-stream.jsonl").read_text().splitlines()
    completed = next(
        json.loads(line)
        for line in lines
        if '"item.completed"' in line and '"command_execution"' in line
    )
    completed["item"]["aggregated_output"] = "y" * 4096
    projector = IncrementalCodexExecProjector(native_line_limit=1024)
    steps = projector.feed_line(json.dumps(completed))
    assert steps and steps[0]["tool_calls"][0]["function_name"]
    content = steps[0]["observation"]["results"][0]["content"]
    assert content.startswith("[Tool result omitted from live preview")


def test_grok_build_oversized_plain_line_is_truncated_with_a_note() -> None:
    projector = IncrementalGrokBuildProjector()
    line = "tracing " + "z" * (grok_build_projection.MAX_SYSTEM_MESSAGE_CHARS + 100)
    steps = projector.feed(["".join(line)], finalize=True).steps
    assert len(steps) == 1
    message = steps[0]["message"]
    assert len(message) < len(line)
    assert "omitted from live preview" in message


def test_limits_are_the_shared_codex_constants() -> None:
    for module in (
        claude_code_projection,
        codex_exec_projection,
        grok_build_projection,
    ):
        assert module.MAX_PREVIEW_STEPS is codex_projection.MAX_PREVIEW_STEPS
        assert (
            module.MAX_SUPPORTED_OVERSIZED_LINE_BYTES
            is codex_projection.MAX_SUPPORTED_OVERSIZED_LINE_BYTES
        )


def test_codex_exec_oversized_record_bounds_the_arguments_too() -> None:
    """A 1 MiB heredoc command is the reason the record is oversized; the
    step must not carry it just because the result was the field replaced."""
    lines = (FIXTURES / "codex-0.150.1-exec-stream.jsonl").read_text().splitlines()
    completed = next(
        json.loads(line)
        for line in lines
        if '"item.completed"' in line and '"command_execution"' in line
    )
    completed["item"]["command"] = "cat <<'EOF'\n" + "x" * (1024 * 1024) + "\nEOF"
    completed["item"]["aggregated_output"] = "ok"
    projector = IncrementalCodexExecProjector(native_line_limit=64 * 1024)
    steps = projector.feed_line(json.dumps(completed))
    assert len(steps) == 1
    serialized = json.dumps(steps[0]).encode()
    assert len(serialized) < 64 * 1024, len(serialized)
    assert "omitted from live preview" in json.dumps(
        steps[0]["tool_calls"][0]["arguments"]
    )
