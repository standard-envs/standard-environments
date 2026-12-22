"""The 414 projectors carry every message whole: no line, result or step cap (PR 2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_cli_core import codex_projection
from ge_cli_core.claude_code_projection import IncrementalClaudeCodeProjector
from ge_cli_core.codex_exec_projection import IncrementalCodexExecProjector
from ge_cli_core.goose_projection import IncrementalGooseProjector
from ge_cli_core.grok_build_projection import IncrementalGrokBuildProjector
from ge_cli_core.harness_shapes import HARNESS_SHAPES
from ge_cli_core.universal_projection import shaped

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


STEPS = 10_001  # one past the old 10,000-step budget


def _goose_message(msg_id: str, text: str) -> str:
    """One goose stream-json assistant message with a single text block."""
    content = [{"type": "text", "text": text}]
    message = {"id": msg_id, "role": "assistant", "created": 1, "content": content}
    return json.dumps({"type": "message", "message": message})


def test_claude_code_has_no_step_count_limit() -> None:
    """Past the old budget every assistant message is still a step."""
    content = [{"type": "text", "text": "hi"}]
    lines = [
        json.dumps(
            {"type": "assistant", "message": {"id": f"m{i}", "content": content}}
        )
        for i in range(STEPS)
    ]
    steps = IncrementalClaudeCodeProjector().feed(lines, finalize=True).steps
    assert len(steps) == STEPS


def test_goose_has_no_step_count_limit() -> None:
    """Past the old budget every goose message is still a step."""
    lines = [_goose_message(f"m{i}", "hi") for i in range(STEPS)]
    steps = IncrementalGooseProjector().feed(lines, finalize=True).steps
    assert len(steps) == STEPS


def test_grok_build_has_no_step_count_limit() -> None:
    """Past the old budget every grok error event is still a step."""
    line = json.dumps({"type": "error", "message": "e"})
    steps = IncrementalGrokBuildProjector().feed([line] * STEPS, finalize=True).steps
    assert len(steps) == STEPS


def test_grok_build_keeps_every_outstanding_call_past_the_old_64() -> None:
    """Calls opened before any update all stay pending and each becomes a step."""
    projector = IncrementalGrokBuildProjector()
    for index in range(100):
        call = {"type": "tool_call", "toolCallId": f"g{index}", "toolName": "sh"}
        assert projector.feed_line(json.dumps(call)) == []
    steps = projector.feed([], finalize=True).steps
    ids = [call["tool_call_id"] for step in steps for call in step["tool_calls"]]
    assert ids == [f"g{index}" for index in range(100)]


class _CountingList(list):
    """A list that counts the items its iterations visit."""

    visits = 0

    def __iter__(self):
        """Count each visited item, then yield it."""
        for item in super().__iter__():
            type(self).visits += 1
            yield item


CALLS = 2_000


def test_claude_code_results_find_their_call_without_rescanning() -> None:
    """Each result checks its pending call in constant work: a wide turn is linear."""

    class Counted(_CountingList):
        """Visits for this test only."""

    projector = IncrementalClaudeCodeProjector()
    projector.pending_tool_calls = Counted()
    uses = [
        {"type": "tool_use", "id": f"c{i}", "name": "Bash", "input": {}}
        for i in range(CALLS)
    ]
    message = {"id": "m1", "role": "assistant", "content": uses}
    projector.feed_line(json.dumps({"type": "assistant", "message": message}))
    results = [
        {"type": "tool_result", "tool_use_id": f"c{i}", "content": "ok"}
        for i in range(CALLS)
    ]
    reply = {"role": "user", "content": results}
    projector.feed_line(json.dumps({"type": "user", "message": reply}))
    assert len(projector.pending_tool_results) == CALLS
    assert Counted.visits < 10 * CALLS


def test_goose_results_find_their_call_without_rescanning() -> None:
    """Each goose tool response checks its pending call in constant work."""

    class Counted(_CountingList):
        """Visits for this test only."""

    projector = IncrementalGooseProjector()
    projector.pending_tool_calls = Counted()
    requests = [
        {
            "type": "toolRequest",
            "id": f"c{i}",
            "toolCall": {"value": {"name": "shell", "arguments": {}}},
        }
        for i in range(CALLS)
    ]
    responses = [
        {
            "type": "toolResponse",
            "id": f"c{i}",
            "toolResult": {"value": {"content": [{"text": "ok"}]}},
        }
        for i in range(CALLS)
    ]
    for role, content in (("assistant", requests), ("user", responses)):
        message = {"id": "m1", "role": role, "created": 1, "content": content}
        projector.feed_line(json.dumps({"type": "message", "message": message}))
    assert len(projector.pending_tool_results) == CALLS
    assert Counted.visits < 10 * CALLS


def test_universal_pending_calls_are_deduplicated_without_rescanning() -> None:
    """Thousands of open calls in one turn: each new call costs constant work."""

    class CountingList(list):
        """A list that counts the items its iterations visit."""

        visits = 0

        def __iter__(self):
            """Count each visited item, then yield it."""
            for item in super().__iter__():
                CountingList.visits += 1
                yield item

    projector = shaped(HARNESS_SHAPES["kimi-cli"])()
    projector.pending_calls = CountingList()
    for index in range(2_000):
        payload = {"type": "function", "id": f"c{index}", "function": {"name": "sh"}}
        params = {"type": "ToolCall", "payload": payload}
        projector.feed_line(
            json.dumps({"jsonrpc": "2.0", "method": "event", "params": params})
        )
    assert len(projector.pending_calls) == 2_000
    assert CountingList.visits < 10 * 2_000


def test_universal_projector_has_no_step_count_limit() -> None:
    """Past the old budget every kimi-code message is still a step."""
    line = json.dumps({"role": "assistant", "content": "hi"})
    projector = shaped(HARNESS_SHAPES["kimi-code"])()
    assert len(projector.feed([line] * STEPS, finalize=True).steps) == STEPS


def _kimi_delta(kind: str, text: str) -> str:
    """One kimi-cli `ContentPart` delta, as the recorded stream writes it."""
    params = {"type": "ContentPart", "payload": {"type": kind, kind: text}}
    return json.dumps({"jsonrpc": "2.0", "method": "event", "params": params})


def test_universal_deltas_are_joined_as_they_arrive(monkeypatch) -> None:
    """Text and thinking deltas are joined in batches; the turn stays one whole step."""
    monkeypatch.setattr(codex_projection, "PENDING_JOIN_PARTS", 3)
    projector = shaped(HARNESS_SHAPES["kimi-cli"])()
    text = [f"word{index:02d} " for index in range(10)]
    thinking = [f"thought{index:02d} " for index in range(10)]
    for word, thought in zip(text, thinking, strict=True):
        projector.feed_line(_kimi_delta("think", thought))
        projector.feed_line(_kimi_delta("text", word))
    assert len(projector.pending_text) == 4
    assert len(projector.pending_thinking) == 4
    [step] = projector.feed([], finalize=True).steps
    assert step["message"] == "".join(text).strip()
    assert step["reasoning_content"] == "".join(thinking).strip()


def test_universal_whole_paragraphs_are_never_joined(monkeypatch) -> None:
    """Whole paragraphs keep their blank-line breaks: only fragments are joined."""
    monkeypatch.setattr(codex_projection, "PENDING_JOIN_PARTS", 2)
    projector = shaped(HARNESS_SHAPES["kimi-cli"])()
    paragraphs = [f"Paragraph {index}." for index in range(5)]
    for paragraph in paragraphs:
        projector.feed_line(_kimi_delta("text", paragraph))
    [step] = projector.feed([], finalize=True).steps
    assert step["message"] == "\n\n".join(paragraphs)


def test_claude_code_blocks_are_joined_as_they_arrive(monkeypatch) -> None:
    """Text and thinking blocks join in batches with their blank-line breaks kept."""
    monkeypatch.setattr(codex_projection, "PENDING_JOIN_PARTS", 3)
    projector = IncrementalClaudeCodeProjector()
    texts = [f"para {i}" for i in range(10)]
    thoughts = [f"thought {i}" for i in range(10)]
    blocks = [{"type": "thinking", "thinking": t} for t in thoughts]
    blocks += [{"type": "text", "text": t} for t in texts]
    message = {"id": "m1", "content": blocks}
    projector.feed_line(json.dumps({"type": "assistant", "message": message}))
    assert len(projector.pending_text) == 4
    assert len(projector.pending_thinking) == 4
    [step] = projector.feed([], finalize=True).steps
    assert step["message"] == "\n\n".join(texts)
    assert step["reasoning_content"] == "\n\n".join(thoughts)


def test_universal_whole_blocks_append_without_rejoining_the_turn() -> None:
    """A non-delta block is added without joining every earlier block of the turn."""
    import tracemalloc

    projector = shaped(HARNESS_SHAPES["kimi-cli"])()
    paragraph = "p" * 1_000
    for index in range(1_000):
        projector._append(projector.pending_text, f"{paragraph}{index}", False)
    tracemalloc.start()
    try:
        projector._append(projector.pending_text, f"{paragraph}last", False)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(projector.pending_text) == 1_001
    assert peak < 100_000


def test_codex_message_parts_are_joined_as_they_arrive(monkeypatch) -> None:
    """Many messages in one turn join in batches; the step's text is unchanged."""
    monkeypatch.setattr(codex_projection, "PENDING_JOIN_PARTS", 3)
    projector = codex_projection.IncrementalCodexProjector()
    texts = ["one", "", "two", "three", "four", "five", "six", "seven"]
    for text in texts:
        projector._add_pending(text, None)
    assert len(projector.pending_parts) < len(texts)
    assert "\n\n".join(projector.pending_parts) == "\n\n".join(t for t in texts if t)


def test_codex_mcp_results_find_their_call_without_scanning_the_turn() -> None:
    """A result finds its pending call by id, so a call-heavy turn stays linear."""

    class CountingList(list):
        """A list that counts how often it is walked."""

        walks = 0

        def __iter__(self):
            """Count the walk, then walk."""
            CountingList.walks += 1
            return super().__iter__()

    projector = codex_projection.IncrementalCodexProjector()
    projector.pending_tool_calls = CountingList()
    for i in range(3):
        projector._consume_tool_call(
            {"call_id": f"c{i}", "name": "search", "arguments": "{}"}
        )
    payload = {
        "call_id": "c2",
        "invocation": {"server": "s", "tool": "search", "arguments": {}},
        "duration": {"secs": 0, "nanos": 1},
        "result": {
            "Ok": {"isError": False, "content": [{"type": "text", "text": "hit"}]}
        },
    }
    assert projector._matched_mcp_result(payload) == ("c2", ["hit"])
    assert CountingList.walks == 0


def test_a_progress_line_keeps_its_last_state_without_listing_every_update() -> None:
    """Only the text after the last carriage return is kept, and only it is built."""
    import tracemalloc

    line = "\r".join(f"{i}%" for i in range(200_000)) + "\rdone"
    projector = shaped(HARNESS_SHAPES["kimi-code"])()
    tracemalloc.start()
    try:
        projector.feed_line(line)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2 * len(line)  # the ANSI strip copies the line once
    [step] = projector.feed([], finalize=True).steps
    assert step["message"] == "done"


def test_universal_prose_lines_are_joined_as_they_arrive(monkeypatch) -> None:
    """A long prose run joins in batches with its line breaks kept, one whole step."""
    monkeypatch.setattr(codex_projection, "PENDING_JOIN_PARTS", 3)
    projector = shaped(HARNESS_SHAPES["kimi-code"])()
    lines = [f"progress line {i}" for i in range(10)]
    for line in lines:
        projector.feed_line(line)
    assert len(projector.prose) == 4
    [step] = projector.feed([], finalize=True).steps
    assert step["message"] == "\n".join(lines)


def test_grok_build_text_deltas_are_joined_as_they_arrive(monkeypatch) -> None:
    """Grok's `text` events are deltas: joined in batches, one whole step."""
    monkeypatch.setattr(codex_projection, "PENDING_JOIN_PARTS", 3)
    projector = IncrementalGrokBuildProjector()
    deltas = [f"part{index:02d}-" for index in range(10)]
    for delta in deltas:
        assert projector.feed_line(json.dumps({"type": "text", "data": delta})) == []
    assert len(projector.pending_text) == 4
    [step] = projector.feed([], finalize=True).steps
    assert step["message"] == "".join(deltas)
