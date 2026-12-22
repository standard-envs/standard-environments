"""Session pieces from made-up Codex logs in the record order Codex 0.179.0 writes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ge_cli_core.claude_code_projection import TracingPeriods
from ge_cli_core.codex_session import project_codex_session


class Log:
    """Write numbered, dated records the way a paginated Codex log holds them."""

    def __init__(self, *, first: int = 0) -> None:
        """Start an empty log whose next record takes ordinal *first*."""
        self.data = b""
        self.ordinal = first
        self.second = 0

    def add(self, kind: str, **payload: Any) -> Log:
        """Append one complete record at the current second."""
        record = {
            "timestamp": f"2026-12-22T00:00:{self.second:02d}.000Z",
            "ordinal": self.ordinal,
            "type": kind,
            "payload": payload,
        }
        self.data += json.dumps(record).encode() + b"\n"
        self.ordinal += 1
        return self

    def meta(self, name: str = "lead", **fields: Any) -> Log:
        """Open the file with its session record."""
        return self.add("session_meta", id=name, cli_version="0.179.0", **fields)

    def prompt(self, text: str) -> Log:
        """Start a turn with the user's message."""
        self.add("event_msg", type="task_started")
        self.add("turn_context", model="made-up-model")
        return self.message("user", text)

    def message(self, role: str, text: str) -> Log:
        """Append one message of either side."""
        content = [{"type": "output_text", "text": text}]
        return self.add("response_item", type="message", role=role, content=content)

    def usage(self, prompt: int, answer: int) -> Log:
        """Append one reply's own usage, written before its tool results."""
        usage = {
            "input_tokens": prompt,
            "cached_input_tokens": 10,
            "output_tokens": answer,
            "total_tokens": prompt + answer,
        }
        return self.add("token_usage_record", usage=usage)

    def call(self, name: str) -> Log:
        """Append a tool call."""
        return self.add(
            "response_item",
            type="function_call",
            call_id=name,
            name="exec_command",
            arguments='{"cmd": "echo made-up"}',
        )

    def result(self, name: str, text: str) -> Log:
        """Append a tool result."""
        return self.add(
            "response_item", type="function_call_output", call_id=name, output=text
        )

    def close(self) -> Log:
        """End one reply; Codex writes this after the reply's tool results."""
        return self.add("event_msg", type="token_count", info=None)


def _texts(steps: list[dict[str, Any]]) -> list[str]:
    """The messages of *steps*, in order."""
    return [step["message"] for step in steps]


def test_reply_waits_for_its_tool_result() -> None:
    """A call is held whole until its result, then sent once with it and its usage."""
    log = Log().meta().prompt("look")
    before = len(log.data)
    log.message("assistant", "looking").call("c1").usage(100, 5)

    waiting = project_codex_session(log.data)
    assert _texts(waiting.steps) == ["look"]
    assert waiting.consumed == before
    assert waiting.total_tokens is None

    log.result("c1", "made-up output").close()
    rest = project_codex_session(
        log.data[waiting.consumed :], next_step_id=waiting.next_step_id
    )
    [step] = rest.steps
    assert (step["step_id"], step["message"]) == (2, "looking")
    assert step["observation"]["results"] == [
        {"source_call_id": "c1", "content": "made-up output"}
    ]
    assert step["metrics"] == {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "cached_tokens": 10,
        "extra": {},
    }
    assert rest.total_tokens == 105
    assert rest.consumed == len(log.data) - waiting.consumed


def test_names_the_model_and_version() -> None:
    """The first piece names both; a later piece without them claims neither."""
    log = Log().meta().prompt("one")
    first = project_codex_session(log.data)
    assert (first.model_name, first.agent_version) == ("made-up-model", "0.179.0")
    more = Log().message("assistant", "two").usage(1, 1).close()
    later = project_codex_session(more.data, next_step_id=2)
    assert (later.model_name, later.agent_version) == (None, None)


def test_partial_last_line_is_read_again() -> None:
    """A half-written record stays unread until its newline arrives."""
    log = Log().meta().prompt("one")
    whole = len(log.data)
    log.message("user", "two")
    cut = project_codex_session(log.data[:-5])
    assert (_texts(cut.steps), cut.consumed) == (["one"], whole)
    assert _texts(project_codex_session(log.data[whole:]).steps) == ["two"]


def test_forced_read_takes_an_unanswered_call_and_unterminated_line() -> None:
    """The session's end sends what is there, saying a result is missing."""
    log = Log().meta().prompt("one").message("assistant", "trying").call("c1")
    data = log.data.rstrip(b"\n")
    assert _texts(project_codex_session(data, final=True).steps) == ["one"]
    ended = project_codex_session(data, final=True, force=True)
    assert _texts(ended.steps) == ["one", "trying"]
    [result] = ended.steps[1]["observation"]["results"]
    assert result["content"] == "[no output recorded]"
    assert ended.consumed == len(data)


def test_stop_takes_a_finished_reply_without_its_closing_record() -> None:
    """A finished turn is sent at its stop, and not for a stop it is newer than."""
    log = Log().meta().prompt("one")
    boundary = len(log.data)
    log.message("assistant", "answer").usage(7, 3)
    assert _texts(project_codex_session(log.data, final=True).steps)[1:] == ["answer"]
    late = project_codex_session(log.data, final=True, final_before=boundary)
    assert (_texts(late.steps), late.consumed) == (["one"], boundary)


def test_copied_parent_history_is_skipped() -> None:
    """A forked child's file repeats its parent; only the child's records count."""
    log = Log().meta("child", subagent_history_start_ordinal=6)
    log.meta("lead").prompt("parent prompt").usage(500, 500)
    assert log.ordinal == 6
    copied = project_codex_session(log.data, subagent=True)
    assert (copied.steps, copied.consumed) == ([], 0)

    log.prompt("child prompt").message("assistant", "child answer").usage(20, 2).close()
    piece = project_codex_session(log.data, subagent=True)
    assert _texts(piece.steps) == ["child prompt", "child answer"]
    assert [step["step_id"] for step in piece.steps] == [1, 2]
    assert piece.total_tokens == 22
    assert piece.consumed == len(log.data)


def test_file_after_a_rewind_is_read_from_its_start() -> None:
    """Its numbering starts above zero, which must not look like copied history."""
    log = Log(first=15).meta(history_base={"end_ordinal_exclusive": 15})
    log.prompt("after rewind").message("assistant", "again")
    usage = {"input_tokens": 120, "output_tokens": 5}
    # Codex's running total drops back to the rewind point; the spent tokens do not.
    log.add("token_usage_record", usage=usage, thread_token_usage={"total_tokens": 231})
    piece = project_codex_session(log.close().data, next_step_id=9)
    assert _texts(piece.steps) == ["after rewind", "again"]
    assert piece.total_tokens == 125


def test_usage_without_a_step_still_counts() -> None:
    """Compaction spends tokens but shows no step."""
    log = Log().add("compacted").usage(40, 4).add("event_msg", type="context_compacted")
    piece = project_codex_session(log.data)
    assert (piece.steps, piece.total_tokens) == ([], 44)


@pytest.mark.parametrize("missing", ["input_tokens", "output_tokens"])
def test_usage_without_a_main_count_is_unknown_not_zero(missing: str) -> None:
    """A partial record gives no metrics rather than a number that is too low."""
    usage = {"input_tokens": 30, "output_tokens": 6}
    del usage[missing]
    log = Log().meta().prompt("one").message("assistant", "two")
    piece = project_codex_session(
        log.add("token_usage_record", usage=usage).close().data
    )
    assert "metrics" not in piece.steps[1]
    assert piece.total_tokens is None


def test_older_logs_take_usage_from_the_closing_record() -> None:
    """Before usage records existed only the closing record had a reply's usage."""
    usage = {"input_tokens": 30, "cached_input_tokens": 4, "output_tokens": 6}
    log = Log().meta().prompt("one").message("assistant", "two")
    for _ in range(2):  # a repeat with no reply before it reports the same usage
        log.add("event_msg", type="token_count", info={"last_token_usage": usage})
    piece = project_codex_session(log.data)
    assert piece.steps[1]["metrics"]["prompt_tokens"] == 30
    assert piece.total_tokens == 36


@pytest.mark.parametrize("off,on", [(3, 5), (1, 3), (1, 5)])
def test_reply_touching_an_off_period_is_never_sent(off: int, on: int) -> None:
    """A reply written while off, or across either switch, is dropped whole."""
    log = Log().meta().prompt("open")
    log.second = 2
    log.message("assistant", "private call").call("c1").usage(9, 9)
    log.second = 4
    log.result("c1", "private result").close()
    log.second = 6
    log.prompt("open again")
    start = 1767225600.0 + 355 * 86400
    piece = project_codex_session(
        log.data, periods=TracingPeriods((start + off, start + on))
    )
    assert _texts(piece.steps) == ["open", "open again"]
    assert piece.total_tokens is None
    assert piece.consumed == len(log.data)


def test_malformed_record_does_not_stop_the_reader() -> None:
    """One unreadable line is passed over and the rest is sent."""
    log = Log().meta()
    log.data += b"{not json\n[1]\n"
    log.prompt("still here")
    piece = project_codex_session(log.data)
    assert _texts(piece.steps) == ["still here"]
    assert piece.consumed == len(log.data)
