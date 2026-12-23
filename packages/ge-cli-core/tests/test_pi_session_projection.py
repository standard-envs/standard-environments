"""Session pieces from made-up Pi 1.10.0 session files."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from ge_cli_core.claude_code_projection import (
    MISSING_RESULT_KEY,
    SessionPiece,
    TracingPeriods,
)
from ge_cli_core.pi_session import project_pi_session

USAGE = {
    "input": 10,
    "output": 5,
    "cacheRead": 2,
    "cacheWrite": 1,
    "reasoning": 3,
    "totalTokens": 18,
}
ZERO_USAGE = {
    "input": 0,
    "output": 0,
    "cacheRead": 0,
    "cacheWrite": 0,
    "reasoning": 0,
    "totalTokens": 0,
}
METRICS = {
    "prompt_tokens": 13,
    "completion_tokens": 5,
    "cached_tokens": 2,
    "extra": {"cache_creation_input_tokens": 1, "reasoning_tokens": 3},
}
EPOCH = datetime(2026, 12, 22, tzinfo=UTC).timestamp()


def _line(event: dict[str, Any]) -> bytes:
    """Encode one Pi session record."""
    return json.dumps(event).encode() + b"\n"


class Log:
    """Write Pi session records with increasing ids and timestamps."""

    def __init__(self) -> None:
        """Start an empty log."""
        self.data = b""
        self.count = 0

    def _ts(self, second: int) -> str:
        """A made-up UTC timestamp in the observed ISO form."""
        return f"2026-12-22T00:00:{second:02d}.000Z"

    def header(
        self,
        session: str = "made-up-session",
        *,
        second: int = 0,
        parent: str | None = None,
    ) -> Log:
        """Open the file with its session header."""
        record: dict[str, Any] = {
            "type": "session",
            "version": 3,
            "id": session,
            "timestamp": self._ts(second),
            "cwd": "/example/project",
        }
        if parent is not None:
            record["parentSession"] = parent
        self.data += _line(record)
        return self

    def add(self, kind: str, *, second: int = 0, **fields: Any) -> Log:
        """Append one record, numbering its entry id."""
        self.count += 1
        record = {
            "type": kind,
            "id": f"e{self.count}",
            "parentId": None if self.count == 1 else f"e{self.count - 1}",
            "timestamp": self._ts(second),
            **fields,
        }
        self.data += _line(record)
        return self

    def model_change(self, model: str = "made-up-model", *, second: int = 0) -> Log:
        """Append a model change record."""
        return self.add("model_change", second=second, provider="madeup", modelId=model)

    def user(self, text: str, *, second: int = 0) -> Log:
        """Append one user text message."""
        return self.add(
            "message",
            second=second,
            message={"role": "user", "content": [{"type": "text", "text": text}]},
        )

    def assistant(
        self,
        text: str = "",
        *,
        second: int = 0,
        thinking: str | None = None,
        calls: list[tuple[str, str, dict[str, Any]]] | None = None,
        usage: dict[str, Any] | None = USAGE,
        model: str | None = "made-up-model",
        provider: str | None = None,
        start_ms: int | float | None = None,
        stop_reason: str | None = None,
    ) -> Log:
        """Append one assistant message."""
        blocks: list[dict[str, Any]] = []
        if thinking is not None:
            blocks.append({"type": "thinking", "thinking": thinking})
        if text:
            blocks.append({"type": "text", "text": text})
        for call_id, name, arguments in calls or []:
            blocks.append(
                {
                    "type": "toolCall",
                    "id": call_id,
                    "name": name,
                    "arguments": arguments,
                }
            )
        message: dict[str, Any] = {
            "role": "assistant",
            "content": blocks,
            "stopReason": stop_reason or ("toolUse" if calls else "stop"),
        }
        if model is not None:
            message["model"] = model
        if provider is not None:
            message["provider"] = provider
        if start_ms is not None:
            message["timestamp"] = start_ms
        if usage is not None:
            message["usage"] = dict(usage)
        return self.add("message", second=second, message=message)

    def queued_user(self, text: str, *, typed_second: int, second: int) -> Log:
        """Append one user message typed at *typed_second* and delivered at *second*."""
        return self.add(
            "message",
            second=second,
            message={
                "role": "user",
                "content": [{"type": "text", "text": text}],
                "timestamp": int((EPOCH + typed_second) * 1000),
            },
        )

    def result(
        self,
        call_id: str,
        text: str,
        *,
        second: int = 0,
        error: bool = False,
    ) -> Log:
        """Append one tool result message."""
        content = [{"type": "text", "text": text}] if text else []
        return self.add(
            "message",
            second=second,
            message={
                "role": "toolResult",
                "toolCallId": call_id,
                "toolName": "bash",
                "content": content,
                "isError": error,
            },
        )


def _messages(piece: SessionPiece) -> list[str]:
    """The messages of *piece* in order."""
    return [step["message"] for step in piece.steps]


def _whole(data: bytes) -> SessionPiece:
    """Read a file whole as at session end."""
    return project_pi_session(data, force=True)


def _in_pieces(
    data: bytes,
    ends: list[int],
    periods: TracingPeriods | None = None,
) -> list[dict[str, Any]]:
    """Grow the file to each of *ends*, re-reading from the consumed byte."""
    steps: list[dict[str, Any]] = []
    offset, next_step_id = 0, 1
    previous: int | None = None
    carried: dict[str, Any] | None = None
    for end in ends:
        if end <= offset:
            continue
        piece = project_pi_session(
            data[offset:end],
            next_step_id=next_step_id,
            periods=periods,
            previous=previous,
            carried=carried,
        )
        steps += piece.steps
        offset += piece.consumed
        next_step_id = piece.next_step_id
        previous = piece.interval
        carried = piece.carried
    last = project_pi_session(
        data[offset:],
        next_step_id=next_step_id,
        periods=periods,
        previous=previous,
        carried=carried,
        force=True,
    )
    return steps + last.steps


def _undated_user(text: str) -> bytes:
    """A user message record with no timestamp anywhere."""
    return _line(
        {
            "type": "message",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        }
    )


def _undated_assistant(
    text: str = "", *, calls: list[tuple[str, str, dict[str, Any]]] | None = None
) -> bytes:
    """An assistant message record with no timestamp anywhere."""
    blocks: list[dict[str, Any]] = []
    if text:
        blocks.append({"type": "text", "text": text})
    for call_id, name, arguments in calls or []:
        blocks.append(
            {"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}
        )
    return _line(
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": blocks,
                "model": "made-up-model",
                "stopReason": "toolUse" if calls else "stop",
                "usage": dict(USAGE),
            },
        }
    )


def _undated_result(call_id: str, text: str) -> bytes:
    """A tool result message record with no timestamp anywhere."""
    return _line(
        {
            "type": "message",
            "message": {
                "role": "toolResult",
                "toolCallId": call_id,
                "toolName": "bash",
                "content": [{"type": "text", "text": text}],
                "isError": False,
            },
        }
    )


def _at_every_split(data: bytes, periods: TracingPeriods) -> list[dict[str, Any]]:
    """The whole steps, with every byte split and line-by-line read checked."""
    whole = project_pi_session(data, periods=periods, force=True).steps
    for end in range(1, len(data)):
        first = project_pi_session(data[:end], periods=periods)
        rest = project_pi_session(
            data[first.consumed :],
            next_step_id=first.next_step_id,
            periods=periods,
            previous=first.interval,
            carried=first.carried,
            force=True,
        )
        assert first.steps + rest.steps == whole, end
    line_ends = [index + 1 for index, byte in enumerate(data) if byte == ord("\n")]
    assert _in_pieces(data, line_ends, periods) == whole
    return whole


def test_user_and_assistant_messages_project_to_ordered_steps() -> None:
    """A user prompt and assistant reply become ordered steps with usage."""
    log = Log().header()
    log.model_change(second=0)
    log.user("made-up ask", second=1)
    log.assistant("made-up answer", second=2, thinking="made-up thought")

    piece = project_pi_session(log.data)

    assert [step["source"] for step in piece.steps] == ["user", "agent"]
    assert [step["step_id"] for step in piece.steps] == [1, 2]
    assert _messages(piece) == ["made-up ask", "made-up answer"]
    assert piece.steps[0]["timestamp"] == "2026-12-22T00:00:01.000Z"
    assistant = piece.steps[1]
    assert assistant["timestamp"] == "2026-12-22T00:00:02.000Z"
    assert assistant["reasoning_content"] == "made-up thought"
    assert assistant["model_name"] == "made-up-model"
    assert assistant["llm_call_count"] == 1
    assert assistant["metrics"] == METRICS
    assert piece.consumed == len(log.data)
    assert piece.next_step_id == 3
    assert piece.total_tokens == 18
    assert piece.model_name == "made-up-model"
    assert piece.agent_version is None

    log.user("more", second=3)
    later = project_pi_session(
        log.data[piece.consumed :], next_step_id=piece.next_step_id
    )
    assert [(step["step_id"], step["message"]) for step in later.steps] == [(3, "more")]


def test_tool_calls_wait_for_results_and_include_errors() -> None:
    """Calls and out-of-order results make one agent step with errors marked."""
    log = Log().header()
    log.model_change()
    log.user("go", second=1)
    log.assistant(
        "looking",
        second=2,
        thinking="plan",
        calls=[
            ("c1", "bash", {"command": "ls"}),
            ("c2", "read", {"path": "x"}),
        ],
    )
    log.result("c2", "file", second=3)
    log.result("c1", "out", second=4, error=True)

    piece = project_pi_session(log.data)

    assert _messages(piece) == ["go", "looking"]
    agent = piece.steps[1]
    assert agent["reasoning_content"] == "plan"
    assert agent["tool_calls"] == [
        {"tool_call_id": "c1", "function_name": "bash", "arguments": {"command": "ls"}},
        {"tool_call_id": "c2", "function_name": "read", "arguments": {"path": "x"}},
    ]
    assert agent["observation"]["results"] == [
        {
            "source_call_id": "c1",
            "content": "out\n\n[error] tool reported failure",
            "extra": {"tool_result_is_error": True},
        },
        {"source_call_id": "c2", "content": "file"},
    ]
    assert agent["metrics"] == METRICS
    assert piece.total_tokens == 18
    assert piece.consumed == len(log.data)


def test_orphan_result_creates_no_step() -> None:
    """A result with no pending call is consumed without showing a step."""
    log = Log().header()
    log.user("go", second=1)
    log.result("ghost", "ignored", second=2)
    log.assistant("done", second=3)

    piece = project_pi_session(log.data)

    assert _messages(piece) == ["go", "done"]
    assert [step["step_id"] for step in piece.steps] == [1, 2]
    assert piece.consumed == len(log.data)


def test_unfinished_tool_call_stays_pending_until_result() -> None:
    """A held call's bytes stay unread until its result arrives."""
    log = Log().header()
    log.user("go", second=1)
    before = len(log.data)
    log.assistant("calling", second=2, calls=[("c1", "bash", {})])

    waiting = project_pi_session(log.data)
    assert _messages(waiting) == ["go"]
    assert waiting.consumed == before
    assert waiting.total_tokens is None

    log.result("c1", "made-up output", second=3)
    rest = project_pi_session(
        log.data[waiting.consumed :], next_step_id=waiting.next_step_id
    )
    [agent] = rest.steps
    assert (agent["step_id"], agent["message"]) == (2, "calling")
    assert agent["observation"]["results"] == [
        {"source_call_id": "c1", "content": "made-up output"}
    ]
    assert rest.total_tokens == 18
    assert rest.consumed == len(log.data) - waiting.consumed


def test_only_later_user_or_assistant_message_closes_unanswered_tool_call() -> None:
    """Ignored records written while a tool runs do not finalize its step."""
    log = Log().header()
    log.user("go", second=1)
    log.assistant("looking", second=2, calls=[("c1", "bash", {})])
    log.model_change("other-model", second=3)
    log.add("thinking_level_change", second=4, thinkingLevel="high")
    log.add("label", second=5, targetId="e3", label="made-up")
    log.add("custom", second=6, customType="made-up", data={"x": 1})
    log.add(
        "compaction",
        second=7,
        summary="made-up summary",
        tokensBefore=18,
        usage=USAGE,
    )
    log.result("c1", "real output", second=8)

    piece = project_pi_session(log.data)

    assert _messages(piece) == ["go", "looking"]
    agent = piece.steps[1]
    assert agent["observation"]["results"] == [
        {"source_call_id": "c1", "content": "real output"}
    ]
    assert piece.model_name == "made-up-model"
    assert piece.consumed == len(log.data)

    closing = Log().header()
    closing.user("go", second=1)
    closing.assistant("looking", second=2, calls=[("c1", "bash", {})])
    closing.user("next", second=3)
    closed = project_pi_session(closing.data)
    assert _messages(closed) == ["go", "looking", "next"]
    assert closed.steps[1]["observation"]["results"] == [
        {
            "source_call_id": "c1",
            "content": "[no output recorded]",
            "extra": {MISSING_RESULT_KEY: True},
        }
    ]


def test_force_takes_a_trailing_call_and_a_whole_unterminated_line() -> None:
    """Session end finalizes a pending step and an unterminated valid line."""
    log = Log().header()
    log.user("go", second=1)
    log.assistant("trying", second=2, calls=[("c1", "bash", {})])
    data = log.data.rstrip(b"\n")

    held = project_pi_session(data, final=True)
    assert _messages(held) == ["go"]
    assert held.consumed < len(data)

    forced = project_pi_session(data, final=True, force=True)
    assert _messages(forced) == ["go", "trying"]
    assert forced.steps[1]["observation"]["results"] == [
        {
            "source_call_id": "c1",
            "content": "[no output recorded]",
            "extra": {MISSING_RESULT_KEY: True},
        }
    ]
    assert forced.consumed == len(data)

    plain = Log().header()
    plain.user("go", second=1)
    plain.assistant("done", second=2)
    unterminated = plain.data.rstrip(b"\n")
    assert _messages(project_pi_session(unterminated)) == ["go"]
    complete = project_pi_session(unterminated, force=True)
    assert _messages(complete) == ["go", "done"]
    assert complete.consumed == len(unterminated)
    torn = project_pi_session(unterminated[:-12], force=True)
    assert _messages(torn) == ["go"]
    assert torn.consumed < len(unterminated) - 12


def test_splitting_the_file_at_every_cut_gives_the_same_steps() -> None:
    """A cut at any line boundary or inside a line changes no step."""
    log = Log().header()
    log.model_change()
    log.user("first", second=1)
    log.assistant("answer", second=2, thinking="why")
    log.user("second", second=3)
    log.assistant("calling", second=4, calls=[("c1", "bash", {})])
    log.result("c1", "output", second=5)
    data = log.data
    expected = _whole(data).steps
    boundaries = [i + 1 for i, byte in enumerate(data) if byte == ord("\n")]
    mid_line = [end - 7 for end in boundaries]
    for end in boundaries + mid_line:
        assert _in_pieces(data, [end]) == expected, end
    every_line = sorted(boundaries + mid_line)
    assert _in_pieces(data, every_line) == expected


def test_malformed_record_does_not_stop_the_reader() -> None:
    """One unreadable line is passed over and the rest is sent."""
    log = Log().header()
    log.data += b"{not json\n[1]\n"
    log.user("still here", second=1)

    piece = project_pi_session(log.data)

    assert _messages(piece) == ["still here"]
    assert piece.consumed == len(log.data)


def test_off_periods_drop_a_turn_touching_a_switch() -> None:
    """A result in an off interval drops the whole call, while visible turns stay."""
    log = Log().header(second=0)
    log.user("open", second=1)
    log.assistant("private call", second=2, calls=[("c1", "bash", {})])
    log.result("c1", "private result", second=4)
    log.user("while off", second=4)
    log.user("open again", second=6)
    log.assistant("answer", second=7)
    periods = TracingPeriods((EPOCH + 3, EPOCH + 5))

    piece = project_pi_session(log.data, periods=periods)

    assert _messages(piece) == ["open", "open again", "answer"]
    assert piece.total_tokens == 18
    assert piece.consumed == len(log.data)


def test_no_dated_record_waits_when_switches_exist() -> None:
    """With switch history, an undated prompt waits for a date but opens no turn."""
    undated = _line({"type": "message", "message": {"role": "user", "content": "x"}})
    periods = TracingPeriods((EPOCH + 3, EPOCH + 5))
    waiting = project_pi_session(undated, periods=periods)
    assert (waiting.steps, waiting.consumed) == ([], 0)

    dated = _line(
        {
            "type": "message",
            "timestamp": "2026-12-22T00:00:06.000Z",
            "message": {"role": "user", "content": "dated"},
        }
    )
    piece = project_pi_session(undated + dated, periods=periods)
    assert _messages(piece) == ["dated"]
    assert piece.consumed == len(undated + dated)


def test_appended_tree_branch_records_are_sent_once() -> None:
    """Reads after a branch append send only the new appended records."""
    log = Log().header()
    log.user("old branch", second=1)
    log.assistant("old answer", second=2)
    first = project_pi_session(log.data)
    old = len(log.data)
    assert _messages(first) == ["old branch", "old answer"]

    log.add(
        "message",
        second=3,
        parentId="e1",
        message={"role": "user", "content": [{"type": "text", "text": "new branch"}]},
    )
    log.assistant("new answer", second=4)
    rest = project_pi_session(log.data[old:], next_step_id=first.next_step_id)
    assert _messages(rest) == ["new branch", "new answer"]
    assert [step["step_id"] for step in rest.steps] == [3, 4]
    assert rest.consumed == len(log.data) - old


def test_compaction_entry_adds_no_step_or_tokens() -> None:
    """Compaction is ignored and messages after it continue once."""
    log = Log().header()
    log.user("before", second=1)
    log.assistant("answer", second=2)
    first = project_pi_session(log.data)
    old = len(log.data)

    log.add(
        "compaction",
        second=3,
        summary="made-up summary",
        tokensBefore=18,
        usage=USAGE,
    )
    log.user("after", second=4)
    log.assistant("after answer", second=5)
    rest = project_pi_session(log.data[old:], next_step_id=first.next_step_id)
    assert _messages(rest) == ["after", "after answer"]
    assert rest.total_tokens == 18
    assert [step["step_id"] for step in rest.steps] == [3, 4]
    assert rest.consumed == len(log.data) - old


def test_clone_drops_copied_history_and_counts_new_tokens_once() -> None:
    """A header with parentSession drops records dated before the fork time."""
    parent = "/example/parent.jsonl"
    old = Log().header(second=1)
    old.user("copied ask", second=2)
    old.assistant("copied answer", second=3)
    copied = old.data.split(b"\n", 1)[1]
    new = Log()
    new.data += _line(
        {
            "type": "session",
            "version": 3,
            "id": "child-session",
            "timestamp": new._ts(10),
            "cwd": "/example/project",
            "parentSession": parent,
        }
    )
    new.data += copied
    new.user("own ask", second=11)
    new.assistant("own answer", second=12)

    piece = project_pi_session(new.data)

    assert _messages(piece) == ["own ask", "own answer"]
    assert piece.total_tokens == 18
    assert [step["step_id"] for step in piece.steps] == [1, 2]
    assert piece.consumed == len(new.data)

    only_copy = Log()
    only_copy.data += _line(
        {
            "type": "session",
            "version": 3,
            "id": "child-session",
            "timestamp": only_copy._ts(10),
            "cwd": "/example/project",
            "parentSession": parent,
        }
    )
    only_copy.data += copied
    assert (
        _messages(project_pi_session(only_copy.data)),
        project_pi_session(only_copy.data).total_tokens,
    ) == ([], None)


def test_missing_model_usage_and_format_version() -> None:
    """Model changes are ignored; a reply's own model is used, else none."""
    log = Log().header()
    log.model_change("changed-model", second=1)
    only_change = project_pi_session(log.data)
    assert (only_change.model_name, only_change.steps, only_change.agent_version) == (
        None,
        [],
        None,
    )
    log.user("hello", second=2)
    log.assistant("plain", second=3, usage=None, model="second-model")
    log.assistant("anonymous", second=4, usage=None, model=None)
    log.add(
        "custom_message",
        second=5,
        content="ignored",
        customType="made-up",
        display=True,
    )
    log.add("branch_summary", second=6, summary="ignored")
    piece = project_pi_session(log.data)
    assert _messages(piece) == ["hello", "plain", "anonymous"]
    assert [step["step_id"] for step in piece.steps] == [1, 2, 3]
    assert "metrics" not in piece.steps[1]
    assert "metrics" not in piece.steps[2]
    assert "model_name" not in piece.steps[2]
    assert piece.steps[1]["model_name"] == "second-model"
    assert piece.total_tokens is None
    assert piece.model_name is None
    assert piece.agent_version is None
    assert piece.consumed == len(log.data)


def test_empty_failed_reply_kept_only_with_tokens() -> None:
    """An empty failed retry with no tokens adds no step; a billed one is kept."""
    log = Log().header()
    log.user("try", second=1)
    log.assistant(
        "",
        second=2,
        usage=ZERO_USAGE,
        stop_reason="error",
    )
    log.assistant("done", second=3)
    no_tokens = project_pi_session(log.data)
    assert _messages(no_tokens) == ["try", "done"]
    assert [step["step_id"] for step in no_tokens.steps] == [1, 2]
    assert no_tokens.total_tokens == 18

    billed = Log().header()
    billed.assistant("", second=1, usage=USAGE, stop_reason="aborted")
    [step] = project_pi_session(billed.data).steps
    assert (step["message"], step["metrics"], step["model_name"]) == (
        "",
        METRICS,
        "made-up-model",
    )
    assert project_pi_session(billed.data).total_tokens == 18


def test_one_hour_cache_write_is_a_subset_of_cache_write() -> None:
    """cacheWrite1h is sent as the one-hour split without being added twice."""
    log = Log().header()
    log.model_change()
    log.user("go", second=1)
    usage = {
        "input": 5,
        "output": 3,
        "cacheRead": 2,
        "cacheWrite": 10,
        "cacheWrite1h": 4,
        "reasoning": 1,
        "totalTokens": 20,
    }
    log.assistant("done", second=2, usage=usage)
    piece = project_pi_session(log.data)
    assert piece.steps[1]["metrics"] == {
        "prompt_tokens": 17,
        "completion_tokens": 3,
        "cached_tokens": 2,
        "extra": {
            "cache_creation_input_tokens": 10,
            "reasoning_tokens": 1,
            "cache_creation": {"ephemeral_1h_input_tokens": 4},
        },
    }
    assert piece.total_tokens == 20


def test_carried_state_is_accepted_and_ignored() -> None:
    """Unknown carried keys are ignored and an unread start stays unopened."""
    empty = Log().header().assistant("done", second=2)
    assert project_pi_session(empty.data, carried={"model": "stale"}).carried == {
        "unopened": True
    }

    log = Log().header().user("go", second=1).assistant("done", second=2)
    piece = project_pi_session(log.data, carried={"model": "stale", "usage": {}})
    assert _messages(piece) == ["go", "done"]
    assert piece.carried == {
        "turn_timestamp": "2026-12-22T00:00:01.000Z",
        "turns": ["2026-12-22T00:00:01.000Z"],
    }
    assert piece.model_name == "made-up-model"
    assert piece.steps[1]["metrics"] == METRICS


def test_fork_cutoff_carries_across_reads_and_through_switch() -> None:
    """A fork cutoff persists in carried across reads and across off/on switches."""
    parent = "/example/parent.jsonl"
    header = _line(
        {
            "type": "session",
            "version": 3,
            "id": "child-session",
            "timestamp": "2026-12-22T00:00:10.000Z",
            "cwd": "/example/project",
            "parentSession": parent,
        }
    )
    first = project_pi_session(header)
    assert first.steps == []
    assert first.consumed == len(header)
    assert first.carried == {
        "fork_cutoff": "2026-12-22T00:00:10+00:00",
        "unopened": True,
    }

    old = Log().header(second=1).user("copied ask", second=2)
    old.assistant("copied answer", second=3)
    copied = old.data.split(b"\n", 1)[1]
    later = Log()
    later.data += copied
    later.user("own ask", second=11).assistant("own answer", second=12)
    later.user("off ask", second=16).assistant("off answer", second=17)
    later.user("resumed ask", second=21).assistant("resumed answer", second=22)

    periods = TracingPeriods((EPOCH + 15, EPOCH + 20))
    second = project_pi_session(
        later.data,
        next_step_id=first.next_step_id,
        periods=periods,
        carried=first.carried,
    )
    assert _messages(second) == [
        "own ask",
        "own answer",
        "resumed ask",
        "resumed answer",
    ]
    assert second.carried == {
        "fork_cutoff": "2026-12-22T00:00:10+00:00",
        "turn_timestamp": "2026-12-22T00:00:21.000Z",
        "turns": [
            "2026-12-22T00:00:11.000Z",
            "2026-12-22T00:00:16.000Z",
            "2026-12-22T00:00:21.000Z",
        ],
    }

    third = project_pi_session(
        copied,
        next_step_id=second.next_step_id,
        periods=periods,
        previous=second.interval,
        carried=second.carried,
    )
    assert third.steps == []
    assert third.carried == second.carried


def test_model_name_tracks_only_emitted_assistant_steps() -> None:
    """Unemitted or empty assistant lines do not overwrite model_name."""
    log = Log().header()
    log.assistant("emitted", second=1, model="model-a")
    log.assistant("", second=2, usage=ZERO_USAGE, stop_reason="error", model="model-b")
    log.assistant(
        "pending",
        second=3,
        calls=[("c1", "bash", {"cmd": "ls"})],
        model=None,
    )
    piece = project_pi_session(log.data)
    assert _messages(piece) == ["emitted"]
    assert piece.model_name == "model-a"

    named_pending = Log().header()
    named_pending.assistant("emitted", second=1, model="model-a")
    named_pending.assistant(
        "pending",
        second=2,
        calls=[("c1", "bash", {"cmd": "ls"})],
        model="model-c",
    )
    assert project_pi_session(named_pending.data).model_name == "model-a"

    closed = Log().header()
    closed.assistant("emitted", second=1, model="model-a")
    closed.assistant(
        "tool",
        second=2,
        calls=[("c1", "bash", {"cmd": "ls"})],
        model="model-b",
    ).result("c1", "ok", second=3)
    assert project_pi_session(closed.data).model_name == "model-b"


def test_aborted_or_errored_tool_call_reply_finalizes_without_results() -> None:
    """Aborted or errored tool-call replies flush at once; toolUse still waits."""
    for reason in ("aborted", "error"):
        log = Log().header().user("go", second=1)
        log.assistant(
            "partial",
            second=2,
            calls=[("c1", "bash", {"cmd": "ls"})],
            usage=USAGE,
            stop_reason=reason,
        )
        piece = project_pi_session(log.data)
        assert _messages(piece) == ["go", "partial"]
        assert piece.steps[1]["tool_calls"] == [
            {"tool_call_id": "c1", "function_name": "bash", "arguments": {"cmd": "ls"}}
        ]
        assert piece.steps[1]["metrics"] == METRICS
        assert piece.total_tokens == 18
        assert piece.consumed == len(log.data)

    waiting = Log().header().user("go", second=1)
    waiting.assistant(
        "running",
        second=2,
        calls=[("c1", "bash", {"cmd": "ls"})],
        usage=USAGE,
        stop_reason="toolUse",
    )
    pending_piece = project_pi_session(waiting.data)
    assert _messages(pending_piece) == ["go"]
    assert pending_piece.total_tokens is None


def test_turn_spanning_tracing_switches_is_dropped() -> None:
    """A reply or tool step stays hidden unless its user prompt shares its interval."""
    # Prompt off (4), reply on (6), next turn on (7, 8).
    p_off = TracingPeriods((EPOCH + 3, EPOCH + 5))
    log = (
        Log()
        .header(second=1)
        .user("off prompt", second=4)
        .assistant("off reply", second=6)
        .user("next prompt", second=7)
        .assistant("next reply", second=8)
    )
    assert _messages(project_pi_session(log.data, periods=p_off)) == [
        "next prompt",
        "next reply",
    ]

    # Prompt off (4), tool call and result on (6).
    tool_off = (
        Log()
        .header(second=1)
        .user("off prompt", second=4)
        .assistant("off tool", second=6, calls=[("c1", "bash", {"cmd": "ls"})])
        .result("c1", "secret", second=6)
        .user("next prompt", second=7)
        .assistant("next reply", second=8)
    )
    assert _messages(project_pi_session(tool_off.data, periods=p_off)) == [
        "next prompt",
        "next reply",
    ]

    # On (2) -> off (3) -> on (5) -> reply (6), without and with tools.
    on_off_on = (
        Log()
        .header(second=1)
        .user("crossed", second=2)
        .assistant("after switch", second=6)
        .user("next prompt", second=7)
        .assistant("next reply", second=8)
    )
    assert _messages(project_pi_session(on_off_on.data, periods=p_off)) == [
        "crossed",
        "next prompt",
        "next reply",
    ]
    on_off_on_tool = (
        Log()
        .header(second=1)
        .user("crossed", second=2)
        .assistant("after tool", second=6, calls=[("c1", "bash", {"cmd": "ls"})])
        .result("c1", "out", second=6)
        .user("next prompt", second=7)
        .assistant("next reply", second=8)
    )
    assert _messages(project_pi_session(on_off_on_tool.data, periods=p_off)) == [
        "crossed",
        "next prompt",
        "next reply",
    ]

    # No prior user message: reply start (4, off) vs outer completion (6, on).
    mid_stream = (
        Log()
        .header(second=1)
        .assistant("started off", second=6, start_ms=int((EPOCH + 4) * 1000))
    )
    assert _messages(project_pi_session(mid_stream.data, periods=p_off)) == []

    # Split reads carry the open turn's user message timestamp for every case.
    for sample, expected_tail in (
        (log, ["next prompt", "next reply"]),
        (tool_off, ["next prompt", "next reply"]),
        (on_off_on, ["next prompt", "next reply"]),
        (on_off_on_tool, ["next prompt", "next reply"]),
    ):
        split_at = sample.data.index(b"\n", sample.data.index(b"\n") + 1) + 1
        first = project_pi_session(sample.data[:split_at], periods=p_off)
        second = project_pi_session(
            sample.data[split_at:],
            next_step_id=first.next_step_id,
            periods=p_off,
            previous=first.interval,
            carried=first.carried,
        )
        assert _messages(second) == expected_tail

    # Rewind (byte 0, carried=None, previous=None) reproduces the exclusion.
    rewound = project_pi_session(log.data, periods=p_off, carried=None, previous=None)
    assert _messages(rewound) == ["next prompt", "next reply"]

    # Fork's copied user message drops before the header; its own reply
    # without a prompt stays private after the switch.
    copied_user = _line(
        {
            "type": "message",
            "id": "u0",
            "parentId": None,
            "timestamp": "2026-12-22T00:00:09.000Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "old"}]},
        }
    )
    fork_header = _line(
        {
            "type": "session",
            "version": 3,
            "id": "forked",
            "timestamp": "2026-12-22T00:00:10.000Z",
            "cwd": "/example/project",
            "parentSession": "/example/parent.jsonl",
        }
    )
    fork_own = Log().assistant("first own reply", second=11).data
    fork_piece = project_pi_session(
        fork_header + copied_user + fork_own,
        periods=TracingPeriods((EPOCH + 5, EPOCH + 8)),
    )
    assert _messages(fork_piece) == []


def test_queued_prompt_typed_off_and_delivered_on_is_dropped() -> None:
    """A prompt typed while off and delivered while on drops its whole turn."""
    periods = TracingPeriods((EPOCH + 3, EPOCH + 5))
    log = (
        Log()
        .header(second=1)
        .queued_user("typed off", typed_second=4, second=6)
        .assistant("reply to queued", second=7)
        .user("after", second=8)
        .assistant("after reply", second=9)
    )
    assert _messages(project_pi_session(log.data, periods=periods)) == [
        "after",
        "after reply",
    ]

    split_at = log.data.index(b"\n", log.data.index(b"\n") + 1) + 1
    first = project_pi_session(log.data[:split_at], periods=periods)
    assert first.steps == []
    second = project_pi_session(
        log.data[split_at:],
        next_step_id=first.next_step_id,
        periods=periods,
        previous=first.interval,
        carried=first.carried,
    )
    assert _messages(second) == ["after", "after reply"]


def test_cost_total_emits_cost_usd_only_when_positive_finite() -> None:
    """Pi keeps bare model names and puts positive finite cost.total in cost_usd."""
    usage = {**USAGE, "cost": {"total": 0.42}}
    log = (
        Log()
        .header()
        .assistant(
            "hi", second=1, model="gemini-4-neon", provider="google", usage=usage
        )
    )
    piece = project_pi_session(log.data)
    assert piece.model_name == "gemini-4-neon"
    assert piece.steps[0]["model_name"] == "gemini-4-neon"
    assert piece.steps[0]["metrics"]["cost_usd"] == 0.42

    for bad in (0, 0.0, -0.5, float("nan"), float("inf"), "0.5", True, None, 10**400):
        bad_usage = {**USAGE, "cost": {"total": bad}}
        bad_log = Log().header().assistant("hi", second=1, usage=bad_usage)
        assert "cost_usd" not in project_pi_session(bad_log.data).steps[0]["metrics"]

    missing_log = Log().header().assistant("hi", second=1, usage=USAGE)
    assert "cost_usd" not in project_pi_session(missing_log.data).steps[0]["metrics"]

    huge_ts = Log().header(second=1).assistant("hi", second=2, start_ms=10**400)
    assert _messages(project_pi_session(huge_ts.data)) == ["hi"]
    huge_periods = TracingPeriods((EPOCH + 3, EPOCH + 5))
    huge_reply = (
        Log()
        .header(second=1)
        .user("go", second=1)
        .assistant("hi", second=2, start_ms=10**400)
    )
    assert _messages(project_pi_session(huge_reply.data, periods=huge_periods)) == [
        "go",
        "hi",
    ]


def test_reasoning_tokens_preserved_without_double_counting() -> None:
    """usage.reasoning lands in metrics.extra.reasoning_tokens, inside output."""
    log = Log().header().assistant("thought", second=1, usage=USAGE)
    piece = project_pi_session(log.data)
    metrics = piece.steps[0]["metrics"]
    assert metrics["extra"]["reasoning_tokens"] == 3
    assert metrics["completion_tokens"] == 5
    assert piece.total_tokens == 18

    no_reasoning = {
        "input": 4,
        "output": 2,
        "cacheRead": 0,
        "cacheWrite": 0,
        "totalTokens": 6,
    }
    plain = Log().header().assistant("plain", second=1, usage=no_reasoning)
    assert (
        "reasoning_tokens"
        not in project_pi_session(plain.data).steps[0]["metrics"]["extra"]
    )


def test_undated_prompt_stays_private_after_a_switch_at_every_split() -> None:
    """A private prompt then an undated prompt and reply send nothing at any split."""
    periods = TracingPeriods((EPOCH + 2, EPOCH + 4))
    log = Log().header(second=0).user("private", second=3)
    log.data += _undated_user("undated")
    log.assistant("reply", second=5)

    steps = _at_every_split(log.data, periods)
    assert [step["message"] for step in steps] == []


def test_undated_prompt_after_public_prompt_stays_private_at_every_split() -> None:
    """After a public prompt, an undated prompt and reply send nothing at any split."""
    periods = TracingPeriods((EPOCH + 2, EPOCH + 4))
    log = Log().header(second=0).user("public", second=1)
    log.data += _undated_user("undated")
    log.assistant("reply", second=5)

    steps = _at_every_split(log.data, periods)
    assert [step["message"] for step in steps] == ["public"]


def test_undated_prompt_without_an_earlier_turn_stays_private_after_a_switch() -> None:
    """An undated prompt opens no turn, so its reply stays private after a switch."""
    periods = TracingPeriods((EPOCH + 2, EPOCH + 4))
    log = Log().header(second=0)
    log.data += _undated_user("undated")
    log.assistant("reply", second=5)

    steps = _at_every_split(log.data, periods)
    assert [step["message"] for step in steps] == []


def _stamp(second: float) -> str:
    """An ISO UTC timestamp on the test clock."""
    return (
        datetime.fromtimestamp(EPOCH + second, UTC).isoformat().replace("+00:00", "Z")
    )


def _timed_user(text: str, at: float, typed: float) -> bytes:
    """A dated user record whose message carries when it was typed."""
    return _line(
        {
            "type": "message",
            "id": text,
            "timestamp": _stamp(at),
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": text}],
                "timestamp": int((EPOCH + typed) * 1000),
            },
        }
    )


def _timed_assistant(
    text: str,
    at: float,
    typed: float,
    *,
    calls: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> bytes:
    """A dated assistant record whose message carries its start time."""
    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    for call_id, name, arguments in calls or []:
        content.append(
            {"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}
        )
    return _line(
        {
            "type": "message",
            "id": text,
            "timestamp": _stamp(at),
            "message": {
                "role": "assistant",
                "content": content,
                "timestamp": int((EPOCH + typed) * 1000),
                "model": "made-up-model",
                "stopReason": "toolUse" if calls else "stop",
                "usage": dict(USAGE),
            },
        }
    )


def _tool_result(text: str, at: float) -> bytes:
    """A dated tool result record for call c1."""
    return _line(
        {
            "type": "message",
            "id": "c1-result",
            "timestamp": _stamp(at),
            "message": {
                "role": "toolResult",
                "toolCallId": "c1",
                "toolName": "bash",
                "content": [{"type": "text", "text": text}],
                "isError": False,
            },
        }
    )


def _probe_log(*, tool_call: bool) -> bytes:
    """The private follow-up delivered after a public steering prompt."""
    log = Log().header(second=0)
    log.data += _timed_user("PRIVATE-1", 2.5, 2.5)
    log.data += _timed_user("public-steer", 5, 5)
    log.data += _timed_assistant("public-reply", 6, 6)
    log.data += _timed_user("PRIVATE-followup", 7, 3)
    if tool_call:
        log.data += _timed_assistant(
            "REPLY-TO-PRIVATE", 8, 8, calls=[("c1", "bash", {"cmd": "ls"})]
        )
        log.data += _tool_result("out", 8)
    else:
        log.data += _timed_assistant("REPLY-TO-PRIVATE", 8, 8)
    log.data += _timed_user("public-2", 9, 9)
    log.data += _timed_assistant("public-reply-2", 10, 10)
    return log.data


EXPECTED_PROBE = [
    ("user", "public-steer"),
    ("agent", "public-reply"),
    ("user", "public-2"),
    ("agent", "public-reply-2"),
]


def test_private_followup_after_public_steer_stays_private_at_every_split() -> None:
    """The private follow-up and its reply never show, whole or at any split."""
    periods = TracingPeriods((EPOCH + 2, EPOCH + 4))

    steps = _at_every_split(_probe_log(tool_call=False), periods)

    assert [(step["source"], step["message"]) for step in steps] == EXPECTED_PROBE


def test_private_followup_tool_reply_stays_private_at_every_split() -> None:
    """A tool-call reply to the private follow-up also stays hidden at every split."""
    periods = TracingPeriods((EPOCH + 2, EPOCH + 4))

    steps = _at_every_split(_probe_log(tool_call=True), periods)

    assert [(step["source"], step["message"]) for step in steps] == EXPECTED_PROBE


@pytest.mark.parametrize("previous", [None, 1])
def test_history_reset_keeps_undated_first_lines_private(
    previous: int | None,
) -> None:
    """After a reset, undated lines before the first date stay unsent."""
    periods = TracingPeriods((EPOCH - 1000, EPOCH + 5))
    data = (
        _undated_user("undated")
        + _timed_user("after", 6, 6)
        + _timed_assistant("answer", 7, 7)
    )
    piece = project_pi_session(
        data,
        periods=periods,
        previous=previous,
        carried={},
        force=True,
    )
    assert [(step["source"], step["message"]) for step in piece.steps] == [
        ("user", "after"),
        ("agent", "answer"),
    ]


@pytest.mark.parametrize(
    "carried", [{}, {"turn_timestamp": ("2026-12-22T00:00:01.000+00:00")}]
)
def test_old_checkpoint_with_undated_first_prompt_sends_only_later_work(
    carried: dict[str, Any],
) -> None:
    """An old checkpoint with no turns sends only work after a dated prompt."""
    periods = TracingPeriods((EPOCH + 2, EPOCH + 4))
    data = (
        _undated_user("undated")
        + _timed_assistant("early reply", 5, 5)
        + _timed_user("dated", 6, 6)
        + _timed_assistant("answer", 7, 7)
        + _timed_user("later", 8, 8)
        + _timed_assistant("later answer", 9, 9)
    )
    piece = project_pi_session(
        data,
        periods=periods,
        previous=0,
        carried=carried,
        force=True,
    )
    assert [(step["source"], step["message"]) for step in piece.steps] == [
        ("user", "dated"),
        ("agent", "answer"),
        ("user", "later"),
        ("agent", "later answer"),
    ]


def test_undated_prompt_and_reply_after_reading_a_visible_turn_stay_private() -> None:
    """A visible turn read before off does not cover a later undated prompt or reply."""
    log = Log().header(second=0).user("visible", second=1)
    log.assistant("answer", second=2)
    early = project_pi_session(log.data, force=True)
    assert _messages(early) == ["visible", "answer"]
    log.data += _undated_user("late") + _undated_assistant("late reply")
    periods = TracingPeriods((EPOCH + 3,))
    second = project_pi_session(
        log.data[early.consumed :],
        next_step_id=early.next_step_id,
        periods=periods,
        previous=early.interval,
        carried=early.carried,
        force=True,
    )
    assert _messages(second) == []
    steps = _at_every_split(log.data, periods)
    assert [step["message"] for step in steps] == ["visible", "answer"]


def test_undated_tool_result_after_off_stays_private_at_every_split() -> None:
    """An undated tool result after off drops its pending tool call at every split."""
    periods = TracingPeriods((EPOCH + 3,))
    log = Log().header(second=0).user("visible", second=1)
    log.assistant("calling", second=2, calls=[("c1", "bash", {"cmd": "ls"})])
    log.data += _undated_result("c1", "secret")
    steps = _at_every_split(log.data, periods)
    assert [step["message"] for step in steps] == ["visible"]


ABORTED = {"stop_reason": "aborted"}


def _stopped(kind: str, reason: str) -> Log:
    """A turn Pi 1.10.0 ends with *reason*, then a turn that finishes."""
    log = Log().header().user("go", second=1)
    calls: list[tuple[str, str, dict[str, Any]]] = [("c1", "bash", {})]
    if kind == "cut-reply":
        log.assistant("word-001", second=2, stop_reason=reason)
    elif kind == "running-tool":
        log.assistant("running", second=2, calls=calls)
        log.result("c1", "Command aborted", second=3, error=True)
        log.assistant("", second=3, usage=ZERO_USAGE, stop_reason=reason)
    else:
        log.assistant("partial", second=2, calls=calls, stop_reason=reason)
    return log.user("again", second=4).assistant("after", second=5)


@pytest.mark.parametrize(
    ("kind", "marks"),
    [
        ("cut-reply", [None, ABORTED, None, None]),
        ("running-tool", [None, None, ABORTED, None, None]),
        ("reply-with-calls", [None, ABORTED, None, None]),
    ],
)
def test_an_aborted_reply_is_marked(kind: str, marks: list[object]) -> None:
    """The record that says aborted is marked and priced, however the file is cut."""
    data = _stopped(kind, "aborted").data
    steps = _whole(data).steps
    assert [step.get("extra") for step in steps] == marks
    assert all("metrics" in step for step in steps if step["source"] == "agent")
    ends = [at + 1 for at, byte in enumerate(data) if byte == ord("\n")]
    for end in ends:
        assert _in_pieces(data, [end]) == steps, end
    assert _in_pieces(data, ends) == steps


@pytest.mark.parametrize("kind", ["cut-reply", "running-tool", "reply-with-calls"])
def test_an_error_stop_is_not_marked(kind: str) -> None:
    """A failed request is no cancel, and its empty record still adds no step."""
    steps = _whole(_stopped(kind, "error").data).steps
    assert not any("extra" in step for step in steps)
    assert all(step["message"] for step in steps)


def test_an_empty_aborted_reply_with_no_usage_adds_no_step() -> None:
    """A step with no usage cannot be priced, so it would blank the run's cost."""
    log = Log().header().user("go", second=1)
    log.assistant("", second=2, usage=None, stop_reason="aborted")
    assert _messages(_whole(log.data)) == ["go"]


def test_a_missing_tool_result_carries_the_shared_flag() -> None:
    """A call whose result never arrived is flagged; a real result is not."""
    missing = Log().header()
    missing.user("go", second=1)
    missing.assistant("trying", second=2, calls=[("c1", "bash", {})])
    missing.user("next", second=3)
    [flagged] = project_pi_session(missing.data).steps[1]["observation"]["results"]
    assert flagged == {
        "source_call_id": "c1",
        "content": "[no output recorded]",
        "extra": {MISSING_RESULT_KEY: True},
    }

    real = Log().header()
    real.user("go", second=1)
    real.assistant("looking", second=2, calls=[("c1", "bash", {})])
    real.result("c1", "real output", second=3)
    [kept] = project_pi_session(real.data).steps[1]["observation"]["results"]
    assert kept == {"source_call_id": "c1", "content": "real output"}
