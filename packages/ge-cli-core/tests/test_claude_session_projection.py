"""A `~/.claude/projects` session file, whole or in pieces, gives the same ATIF steps.
Fixtures are cut from real 2.1.354 and 2.1.296 files, with texts and ids invented."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ge_cli_core.claude_code_projection import (
    IncrementalClaudeCodeProjector,
    SessionPiece,
    TracingPeriods,
    project_claude_session,
)

FIXTURES = Path(__file__).parent / "data" / "claude_session"
LEAD = FIXTURES / "session.jsonl"
SUBAGENT = FIXTURES / "session" / "subagents" / "agent-a1.jsonl"
USAGE = {
    "input_tokens": 2,
    "output_tokens": 9,
    "cache_read_input_tokens": 5,
    "cache_creation_input_tokens": 1,
}


def _line(kind: str, message: dict[str, Any], **event: Any) -> bytes:
    """One session-file line as Claude Code writes it."""
    row = {"type": kind, "isSidechain": False, "version": "2.1.354", **event}
    return json.dumps({**row, "message": {"role": kind, **message}}).encode() + b"\n"


def _assistant(
    block: dict[str, Any],
    stop_reason: str | None,
    *,
    msg_id: str = "msg-1",
    model: str = "claude-opus-5-6",
) -> bytes:
    """An assistant line holding one content block, as session files split them."""
    message = {"id": msg_id, "model": model, "content": [block], "usage": USAGE}
    return _line("assistant", {**message, "stop_reason": stop_reason})


PROMPT = _line("user", {"content": "go"})
THOUGHT = _assistant({"type": "thinking", "thinking": "hm"}, "end_turn")
ANSWER = _assistant({"type": "text", "text": "done"}, "end_turn")
CALL = _assistant(
    {"type": "tool_use", "id": "toolu-1", "name": "Bash", "input": {}}, "tool_use"
)
RESULT = _line(
    "user",
    {"content": [{"type": "tool_result", "tool_use_id": "toolu-1", "content": "ok"}]},
    toolUseResult={"stdout": "out", "stderr": ""},
)


def _whole(data: bytes, *, subagent: bool = False) -> SessionPiece:
    """The file read in one go, as at session end."""
    return project_claude_session(data, subagent=subagent, force=True)


def _in_pieces(
    data: bytes, ends: list[int], *, subagent: bool, final: bool
) -> list[dict[str, Any]]:
    """Grow the file to each of *ends*, re-reading from the last consumed byte, then
    force the rest at session end."""
    steps: list[dict[str, Any]] = []
    offset, next_step_id = 0, 1
    for end in ends:
        piece = project_claude_session(
            data[offset:end],
            next_step_id=next_step_id,
            subagent=subagent,
            final=final,
        )
        steps += piece.steps
        offset, next_step_id = offset + piece.consumed, piece.next_step_id
    last = project_claude_session(
        data[offset:], next_step_id=next_step_id, subagent=subagent, force=True
    )
    return steps + last.steps


@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("path", [LEAD, SUBAGENT], ids=["lead", "subagent"])
def test_a_file_fed_in_pieces_gives_the_whole_files_steps(
    path: Path, final: bool
) -> None:
    """A cut at any line boundary, or inside a line, changes no step."""
    data, subagent = path.read_bytes(), path is SUBAGENT
    expected = _whole(data, subagent=subagent).steps
    boundaries = [i + 1 for i, byte in enumerate(data) if byte == ord("\n")]
    mid_line = [end - 7 for end in boundaries]
    for end in boundaries + mid_line:
        assert _in_pieces(data, [end], subagent=subagent, final=final) == expected, end
    every_line = sorted(boundaries + mid_line)
    assert _in_pieces(data, every_line, subagent=subagent, final=final) == expected


def test_reply_keeps_its_first_time_across_uploads() -> None:
    """The first tool result arrives between blocks of the same assistant reply."""
    data = LEAD.read_bytes()
    cut = len(b"".join(data.splitlines(keepends=True)[:7]))
    whole = _whole(data).steps
    assert [step["timestamp"] for step in whole] == [
        "2026-12-01T10:00:00.000Z",
        "2026-12-01T10:00:02.000Z",
        "2026-12-01T10:00:22.000Z",
        "2026-12-01T10:00:35.000Z",
    ]
    assert _in_pieces(data, [cut], subagent=False, final=True) == whole


@pytest.mark.parametrize("first", ["2026-12-01T10:00:04.000Z", None, 42])
def test_earliest_dated_block_wins_and_the_next_reply_starts_undated(
    first: object,
) -> None:
    """Both the platform stream and session reader keep times local to a message."""
    earlier = "2026-12-01T10:00:03.000Z"
    lines = [
        json.dumps({**json.loads(THOUGHT), "timestamp": first}),
        json.dumps({**json.loads(ANSWER), "timestamp": earlier}),
        _assistant(
            {"type": "text", "text": "next"}, "end_turn", msg_id="msg-2"
        ).decode(),
    ]
    stream = IncrementalClaudeCodeProjector().feed(lines, finalize=True)
    session = _whole("\n".join(lines).encode())
    for projection in (stream, session):
        assert [step["timestamp"] for step in projection.steps] == [earlier, None]


def test_the_whole_lead_file_gives_its_turns_tools_and_tokens() -> None:
    """One step per turn, its results attached and its output tokens counted."""
    piece = _whole(LEAD.read_bytes())

    assert [step["source"] for step in piece.steps] == ["user", *["agent"] * 3]
    assert [step["step_id"] for step in piece.steps] == [1, 2, 3, 4]
    assert piece.consumed == LEAD.stat().st_size
    assert (piece.model_name, piece.agent_version) == ("claude-opus-5-6", "2.1.354")
    # A message split over several lines, results between them, is one step.
    split = piece.steps[1]
    assert [call["function_name"] for call in split["tool_calls"]] == [
        "Bash",
        "Bash",
        "Bash",
        "mcp__example__tool",
        "Bash",
    ]
    results = split["observation"]["results"]
    assert "[stdout]\nstdout " in results[0]["content"]
    assert not any("tool_result_missing" in r.get("extra", {}) for r in results)
    # A transcript holds final usage, so output tokens count; the stream's do not.
    metrics = [step["metrics"] for step in piece.steps[1:]]
    assert all(m["completion_tokens"] > 0 for m in metrics)
    assert piece.total_tokens == sum(
        m["prompt_tokens"] + m["completion_tokens"] for m in metrics
    )


def test_a_meta_line_the_cli_injected_is_not_a_step() -> None:
    """An `isMeta` user line never shows as something a person typed."""
    rows = [json.loads(line) for line in LEAD.read_text().splitlines()]
    meta = next(row for row in rows if row.get("isMeta"))
    injected = meta["message"]["content"][0]["text"]

    assert injected not in [s["message"] for s in _whole(LEAD.read_bytes()).steps]


def test_sidechain_lines_belong_only_to_the_subagents_own_file() -> None:
    """The same sidechain lines give nothing when read as the lead's file."""
    assert _whole(SUBAGENT.read_bytes(), subagent=True).steps
    assert _whole(SUBAGENT.read_bytes()).steps == []


def test_final_waits_for_the_text_line_of_a_split_answer() -> None:
    """The thinking line already says `end_turn`; the answer's text is still to come."""
    early = project_claude_session(PROMPT + THOUGHT, final=True)
    assert [s["message"] for s in early.steps] == ["go"]
    assert early.consumed == len(PROMPT)

    later = project_claude_session(
        THOUGHT + ANSWER, next_step_id=early.next_step_id, final=True
    )

    [answer] = later.steps
    assert (answer["step_id"], answer["message"]) == (2, "done")
    assert answer["reasoning_content"] == "hm"
    assert later.consumed == len(THOUGHT + ANSWER)


def test_a_finished_answer_is_held_until_final_says_the_turn_stopped() -> None:
    """Without `final`, the newest turn waits for a later line to close it."""
    held = project_claude_session(PROMPT + ANSWER)

    assert [s["message"] for s in held.steps] == ["go"]
    assert held.consumed == len(PROMPT)
    assert project_claude_session(PROMPT + ANSWER, final=True).steps[-1]["message"] == (
        "done"
    )


@pytest.mark.parametrize(
    "unfinished",
    [
        CALL + RESULT,
        _assistant({"type": "text", "text": "done"}, None),
    ],
    ids=["a tool turn", "no stop reason"],
)
def test_only_force_takes_an_unfinished_turn(unfinished: bytes) -> None:
    """`final` leaves a turn that may still grow; session end takes it."""
    held = project_claude_session(PROMPT + unfinished, final=True)
    assert [s["source"] for s in held.steps] == ["user"]
    assert held.consumed == len(PROMPT)

    forced = project_claude_session(PROMPT + unfinished, force=True)

    assert [s["source"] for s in forced.steps] == ["user", "agent"]
    assert forced.consumed == len(PROMPT + unfinished)


def test_force_takes_a_whole_last_line_with_no_newline_and_leaves_a_torn_one() -> None:
    """At session end an unterminated line counts only if it is whole JSON."""
    whole_line = PROMPT + ANSWER.rstrip(b"\n")
    assert project_claude_session(whole_line).consumed == len(PROMPT)
    assert project_claude_session(whole_line, force=True).consumed == len(whole_line)

    torn = project_claude_session(PROMPT + ANSWER[:-20], force=True)

    assert torn.consumed == len(PROMPT)
    assert [s["message"] for s in torn.steps] == ["go"]


def test_an_api_errors_synthetic_model_does_not_name_the_session() -> None:
    """The error's step stays `<synthetic>`; the session keeps its real model."""
    error = _assistant(
        {"type": "text", "text": "API Error"}, "stop_sequence", model="<synthetic>"
    )
    after = _assistant({"type": "text", "text": "ok"}, "end_turn", msg_id="msg-2")

    piece = _whole(PROMPT + error + after)

    assert piece.model_name == "claude-opus-5-6"
    assert [s.get("model_name") for s in piece.steps] == [
        None,
        "<synthetic>",
        "claude-opus-5-6",
    ]


@pytest.mark.parametrize(
    "broken",
    [{}, {"content": None}, {"id": "msg-1"}],
    ids=["no id or content", "null content", "no content in the pending turn"],
)
def test_an_assistant_line_with_no_content_is_skipped(broken: dict[str, Any]) -> None:
    """The stream projector skips such a line, so a session file must not raise."""
    odd = _line("assistant", {"stop_reason": "end_turn", **broken})

    steps = _whole(PROMPT + odd + THOUGHT + odd + ANSWER).steps

    assert [s["message"] for s in steps] == ["go", "done"]


def test_the_stream_projector_reads_none_of_the_session_only_keys() -> None:
    """Live runs project as before: no `toolUseResult`, meta rule or output count."""
    meta = _line("user", {"content": "caveat"}, isMeta=True, isSidechain=True)
    lines = [line.decode() for line in (PROMPT, CALL, RESULT, meta)]

    steps = IncrementalClaudeCodeProjector().feed(lines, finalize=True).steps

    assert [s["message"] for s in steps] == ["go", "", "caveat"]
    assert steps[1]["observation"]["results"][0]["content"] == "ok"
    assert steps[1]["metrics"]["completion_tokens"] is None


def test_subagent_waits_for_tool_stop_reason_despite_matching_result() -> None:
    """Another call can share this message while stop_reason is still null."""
    call = _assistant(
        {"type": "tool_use", "id": "toolu-1", "name": "Read", "input": {}}, None
    )
    data = call + RESULT
    held = project_claude_session(data, subagent=True, final=True)
    assert held.steps == [] and held.consumed == 0
    [step] = project_claude_session(data, subagent=True, force=True).steps
    assert step["observation"]["results"][0]["content"] == "ok\n\n[stdout]\nout"


def _tool(call: str, *, msg_id: str = "msg-1") -> tuple[bytes, bytes]:
    """One call's line in reply *msg_id*, and the line with its result."""
    block = {"type": "tool_use", "id": call, "name": "Bash", "input": {}}
    result = {"type": "tool_result", "tool_use_id": call, "content": call}
    return (
        _assistant(block, "tool_use", msg_id=msg_id),
        _line("user", {"content": [result]}),
    )


def test_a_finished_batch_waits_until_the_file_has_all_of_it() -> None:
    """Claude Code writes a quick call's result before the reply's later calls."""
    (quick, quick_done), (slow, slow_done) = _tool("quick"), _tool("slow")
    lines = [quick, quick_done, slow, slow_done]
    batches = [["quick", "slow"]]
    for count in range(len(lines)):
        data = b"".join(lines[:count])
        held = project_claude_session(data, batches=batches)
        assert (held.steps, held.consumed) == ([], 0), count
    data = b"".join(lines)
    piece = project_claude_session(data, batches=batches)
    assert piece.steps == _whole(data).steps
    assert len(piece.steps) == 1 and piece.consumed == len(data)


def test_a_finished_batch_never_sends_the_next_reply() -> None:
    """The next reply's quick result can be in the file before its later calls."""
    (first, first_done), (quick, quick_done) = _tool("a"), _tool("b", msg_id="msg-2")
    data = first + first_done + quick + quick_done
    piece = project_claude_session(data, batches=[["a"]])
    [step] = piece.steps
    assert [call["tool_call_id"] for call in step["tool_calls"]] == ["a"]
    assert piece.consumed == len(first + first_done)


def _at(second: int, line: bytes) -> bytes:
    """Date one session-file line on the test's clock, whose switches are seconds."""
    stamp = f"1970-01-01T00:00:{second:02}.000Z"
    return json.dumps({**json.loads(line), "timestamp": stamp}).encode() + b"\n"


def _said(text: Any, second: int, **event: Any) -> bytes:
    """A dated user line."""
    return _at(second, _line("user", {"content": text}, **event))


def _reply(text: str, second: int) -> bytes:
    """A dated reply of its own message id."""
    return _at(second, _assistant({"type": "text", "text": text}, None, msg_id=text))


def _shown(
    lines: list[bytes],
    *switches: float,
    subagent: bool = False,
    carried: dict[str, Any] | None = None,
) -> list[str]:
    """What is sent, the same wherever one read ends and the next begins."""
    data, periods = b"".join(lines), TracingPeriods(switches)
    whole = project_claude_session(
        data, subagent=subagent, force=True, periods=periods, carried=carried
    )
    for count in range(1, len(lines)):
        end = len(b"".join(lines[:count]))
        first = project_claude_session(
            data[:end], subagent=subagent, periods=periods, carried=carried
        )
        rest = project_claude_session(
            data[first.consumed :],
            subagent=subagent,
            next_step_id=first.next_step_id,
            force=True,
            periods=periods,
            previous=first.interval,
            carried=first.carried,
        )
        assert first.steps + rest.steps == whole.steps
    return [step["message"] for step in whole.steps]


#: What is no time at all, and one past any clock.
BAD_TIMES = [None, "3000", True, -3000, float("nan"), float("-inf"), 10**400]


@pytest.mark.parametrize("prompt", [1, 3], ids=["crossed", "begun-off"])
def test_a_turn_tracing_was_off_in_shows_nothing_after_the_switch(prompt: int) -> None:
    """Tracing comes back before the reply; only the next prompt is sent again."""
    lines = [
        _said("open", 0),
        _said("ask", prompt),
        _reply("late", 5),
        _at(6, CALL),
        _at(6, RESULT),
        _said("next", 7),
        _reply("answer", 8),
    ]
    before = ["open"] + ["ask"] * (prompt == 1)
    assert _shown(lines, 2, 4) == [*before, "next", "answer"]


@pytest.mark.parametrize(
    ("typed", "read", "expected"),
    [
        (3000, 5, []),
        (1000, 5, []),
        (1000, 3, []),
        (4500, 5, ["queued", "answer"]),
        *[(bad, 5, ["queued", "answer"]) for bad in BAD_TIMES],
    ],
)
def test_a_queued_prompt_counts_from_when_it_was_typed(
    typed: Any, read: int, expected: list[str]
) -> None:
    """Claude Code dates the line when it takes the prompt off its queue."""
    lines = [
        _said("open", 0),
        _said("queued", read, sentAtMs=typed, promptSource="queued"),
        _reply("answer", 6),
        _said("next", 7),
    ]
    assert _shown(lines, 2, 4) == ["open", *expected, "next"]
    assert _shown(lines[1:], 2, 4) == [*expected, "next"]


def test_a_prompt_queued_in_a_private_turn_does_not_let_its_subagent_out() -> None:
    """Typed at 5, after the switch; the private turn starts a sub-agent at 6."""
    periods = TracingPeriods((2, 4))
    lead = _said("private", 3) + _said("queued", 7, sentAtMs=5000)
    carried = project_claude_session(lead, periods=periods).carried or {}
    child = [_said("task", 6), _reply("work", 8)]
    assert _shown(child, 2, 4, carried={"parent": carried["turns"]}) == []


def test_the_first_switch_ever_finds_the_prompt_read_before_it() -> None:
    """The prompt was read while the project had no switch history at all."""
    prompt, reply = _said("ask", 1), _reply("late", 5)
    first = project_claude_session(prompt)
    rest = project_claude_session(
        reply + _said("next", 6),
        force=True,
        periods=TracingPeriods((2, 4)),
        previous=first.interval,
        carried=first.carried,
    )
    assert [step["message"] for step in rest.steps] == ["next"]


NOTICE = "<task-notification>\n<task-id>a1</task-id>\n<result>made up</result>"


@pytest.mark.parametrize(
    ("text", "event"),
    [
        ([{"type": "tool_result", "tool_use_id": "gone", "content": "ok"}], {}),
        ([{"type": "text", "text": "body of a command"}], {"isMeta": True}),
        ("This session is being continued", {"isCompactSummary": True}),
        (NOTICE, {"promptSource": "system"}),
        (NOTICE, {}),
        ("made up by the program", {"promptSource": "system"}),
        ([{"type": "text", "text": "[Request interrupted by user for tool use]"}], {}),
        ("<bash-stdout>made-up</bash-stdout><bash-stderr></bash-stderr>", {}),
        ("<command-name>/compact</command-name>\n<command-message>c", {}),
        ("<local-command-stdout>Compacted</local-command-stdout>", {}),
        ("sub-agent work in the lead's own file", {"isSidechain": True}),
        ("  ", {}),
    ],
)
def test_a_line_nobody_typed_does_not_open_a_turn(
    text: Any, event: dict[str, Any]
) -> None:
    """None of these may let the rest of a private turn out."""
    lines = [_said("private", 3), _said(text, 5, **event), _reply("late", 6)]
    assert _shown([*lines, _said("next", 7)], 2, 4) == ["next"]


@pytest.mark.parametrize(
    "text",
    [
        "typed",
        [{"type": "text", "text": "typed"}],
        "<command-message>mine</command-message>\n<command-name>/mine</command-name>",
        "<bash-input>echo made-up</bash-input>",
    ],
)
def test_a_typed_prompt_opens_a_turn(text: Any) -> None:
    """The model answers each of these, so sending resumes with it."""
    lines = [_said("private", 3), _said(text, 5), _reply("answer", 6)]
    assert _shown(lines, 2, 4)[1:] == ["answer"]


@pytest.mark.parametrize(
    ("text", "event"),
    [("This session is being continued", {"isCompactSummary": True}), (NOTICE, {})],
)
def test_a_recap_is_sent_only_before_a_switch(text: str, event: dict[str, Any]) -> None:
    """It can repeat private turns, even in a turn that is sent itself."""
    recap = _said(text, 6, **event)
    lines = [_said("ask", 1), _reply("answer", 1), _said("next", 5), recap]
    assert _shown(lines) == ["ask", "answer", "next", text]
    assert _shown(lines, 8) == ["ask", "answer", "next", text]
    assert _shown(lines, 2, 4) == ["ask", "answer", "next"]
    assert _shown([recap, _said("next", 7)], 2, 4) == ["next"]


@pytest.mark.parametrize("carried", [None, {"sent_id": "m"}])
def test_an_old_checkpoint_sends_nothing_before_the_next_prompt(
    carried: dict[str, Any] | None,
) -> None:
    """An earlier build saved an offset past the prompt, and nothing about it."""
    calls = [{"type": "tool_use", "id": "a", "name": "Bash", "input": {}}]
    done = {"type": "tool_result", "tool_use_id": "a", "content": "late"}
    held = [
        _reply("late", 5),
        _at(5, _line("assistant", {"id": "m", "content": calls})),
    ]
    lines = [*held, _said([done], 5), _said("next", 7), _reply("answer", 8)]
    piece = project_claude_session(
        b"".join(lines),
        force=True,
        periods=TracingPeriods((2, 4)),
        previous=0,
        carried=carried,
    )
    assert [step["message"] for step in piece.steps] == ["next", "answer"]


#: What a session is started with when a hook wakes it and nobody types.
WAKE = "<task-notification>\n<summary>Stop hook feedback</summary>"


def _woken(second: int) -> bytes:
    """The line a program's prompt leaves."""
    return _said(WAKE, second, promptSource="system")


#: Dated lines that start no work, as `/clear` leaves them.
CLEARED = [
    ("<local-command-caveat>made up", {"isMeta": True}),
    ("<command-name>/clear</command-name>", {}),
]


@pytest.mark.parametrize("cleared", [False, True], ids=["new", "cleared"])
@pytest.mark.parametrize(
    ("woken", "expected"), [(3, []), (1, []), (5, ["work", WAKE, "more"])]
)
def test_the_first_work_of_a_log_without_a_prompt_opens_its_turn(
    woken: int, expected: list[str], cleared: bool
) -> None:
    """A hook woke it. The first notice may be about work before the log began."""
    lines = [_woken(woken), _reply("work", max(woken, 5))]
    if expected:
        lines += [_woken(7), _reply("more", 8)]
    if cleared:
        lines = [_said(text, woken, **event) for text, event in CLEARED] + lines
    assert _shown(lines, 2, 4) == expected


def test_a_wake_does_not_reopen_a_private_turn() -> None:
    """It can carry on what the prompt before it asked."""
    lines = [_said("private", 3), _woken(5), _reply("late", 6)]
    assert _shown([*lines, _said("next", 7)], 2, 4) == ["next"]


def test_a_reply_alone_opens_a_logs_first_turn() -> None:
    """Nothing before it says otherwise, and a sub-agent's line there does not count."""
    aside = _at(3, _line("assistant", {"id": "s", "content": []}, isSidechain=True))
    assert _shown([_reply("work", 5)], 2, 4) == ["work"]
    assert _shown([_reply("begun", 3), _reply("late", 5)], 2, 4) == []
    assert _shown([aside, _reply("work", 5)], 2, 4) == ["work"]


def test_a_log_that_opens_with_a_summary_waits_for_a_prompt() -> None:
    """The summary can repeat private turns of the log before it."""
    summary = _said("This session is being continued", 5, isCompactSummary=True)
    lines = [summary, _reply("late", 6), _woken(6), _reply("later", 6)]
    assert _shown([*lines, _said("next", 7)], 2, 4) == ["next"]


def test_a_woken_session_read_before_the_switch_stays_private_after() -> None:
    """The first read knew of no switch and still kept when the turn began."""
    first = project_claude_session(_woken(1), periods=TracingPeriods())
    assert [step["message"] for step in first.steps] == [WAKE]
    rest = project_claude_session(
        _reply("late", 5) + _said("next", 7),
        force=True,
        periods=TracingPeriods((2, 4)),
        previous=first.interval,
        carried=first.carried,
    )
    assert [step["message"] for step in rest.steps] == ["next"]


@pytest.mark.parametrize("parent", [[5], [3, 5], [None, 5]])
def test_a_subagent_that_may_inherit_private_work_sends_no_recap(
    parent: list[int | None],
) -> None:
    """A fork takes over its parent's conversation, and hands it to its own fork."""
    known = [at and f"1970-01-01T00:00:{at:02}.000Z" for at in parent]
    lines = [
        _said("task", 6),
        _said("sum", 7, isCompactSummary=True),
        _said(NOTICE, 7),
        _reply("work", 8),
    ]
    recaps = ["sum", NOTICE] if parent == [5] else []
    expected = ["task", *recaps, "work"]
    carried: dict[str, Any] = {"parent": known}
    for _ in ("child", "grandchild"):
        assert _shown(lines, 2, 4, subagent=True, carried=carried) == expected
        piece = project_claude_session(
            b"".join(lines),
            subagent=True,
            periods=TracingPeriods((2, 4)),
            carried=carried,
        )
        carried = {"parent": (piece.carried or {})["turns"]}


@pytest.mark.parametrize("carried", [None, {"parent": ["1970-01-01T00:00:05.000Z"]}])
def test_a_subagent_whose_start_was_not_saved_stays_private(
    carried: dict[str, Any] | None,
) -> None:
    """An earlier build read its first prompt and saved nothing about it."""
    piece = project_claude_session(
        _said("more", 6) + _reply("late", 7),
        subagent=True,
        force=True,
        periods=TracingPeriods((2, 4)),
        previous=0,
        carried=carried,
    )
    assert piece.steps == []


@pytest.mark.parametrize(
    ("parent", "expected"),
    [([1, 3], []), ([3, 6], []), ([4], ["task", "work"]), (None, ["task", "work"])],
    ids=["private", "later-prompt", "public", "parent-unknown"],
)
def test_a_subagent_shows_only_what_its_parents_turn_does(
    parent: list[int] | None, expected: list[str]
) -> None:
    """It starts at 5, after tracing came back, and its own log says no more."""
    known = [f"1970-01-01T00:00:{at:02}.000Z" for at in parent or ()]
    piece = project_claude_session(
        _said("task", 5, isSidechain=True)
        + _at(
            7,
            _line(
                "assistant",
                {"id": "m", "content": [{"type": "text", "text": "work"}]},
                isSidechain=True,
            ),
        ),
        subagent=True,
        force=True,
        periods=TracingPeriods((2, 4)),
        carried={"parent": known} if known else None,
    )
    assert [step["message"] for step in piece.steps] == expected


def test_a_message_does_not_reopen_a_private_subagent() -> None:
    """Its own work goes on around the message its parent's public turn sends it."""
    known = {"parent": [f"1970-01-01T00:00:{at:02}.000Z" for at in (3, 7)]}
    lines = [_said("task", 5), _said("more", 8), _reply("work", 9)]
    assert _shown(lines, 2, 4, carried=known) == []


@pytest.mark.parametrize("parent", [[3, 6], None], ids=["known", "unknown"])
def test_a_message_does_not_reopen_a_subagent_started_while_off(
    parent: list[int] | None,
) -> None:
    """Its parent's prompt at 3 was private too, and the message at 7 is public."""
    times = [f"1970-01-01T00:00:{at:02}.000Z" for at in parent or ()]
    lines = [_said("task", 3), _said("more", 7), _reply("work", 8)]
    known = {"parent": times} if parent else None
    assert _shown(lines, 2, 4, subagent=True, carried=known) == []


LATE = {"type": "text", "text": "late"}


def _times(known: dict[str, list[int]]) -> dict[str, Any]:
    """Saved turns, given as seconds on the test's clock."""
    return {
        name: [f"1970-01-01T00:00:{at:02}.000Z" for at in times]
        for name, times in known.items()
    }


@pytest.mark.parametrize(
    "known",
    [{"parent": [3]}, {"parent": [3, 7]}, {"parent": [3, 7], "turns": []}, {}],
    ids=["private-parent", "later-prompt", "already-private", "lead"],
)
def test_a_prompt_without_a_time_stays_private_after_a_switch(
    known: dict[str, list[int]],
) -> None:
    """Nothing says whether it came before the switch, so its reply stays too."""
    undated = [
        _line("user", {"content": "ask"}, timestamp=None),
        _line("assistant", {"id": "m", "content": [LATE]}, timestamp=None),
    ]
    lines = [*undated, _reply("late", 5), _said("next", 8), _reply("answer", 9)]
    subagent = "parent" in known
    carried = _times(known)
    shown = _shown(lines, 2, 4, subagent=subagent, carried=carried)
    assert shown == ([] if subagent else ["next", "answer"])
    assert _shown(lines, subagent=subagent, carried=carried)[0] == "ask"


@pytest.mark.parametrize("parent", [[3], [3, 10], [4], [4, 10]])
@pytest.mark.parametrize("start", ["", "[Request interrupted by user]"])
def test_a_subagent_with_no_prompt_known_stays_private_after_a_switch(
    start: str, parent: list[int]
) -> None:
    """Its log does not say which of its parent's turns started it."""
    lines = [_reply("work", 5), _reply("more", 6), _reply("later", 11)]
    if start:
        lines.insert(0, _said(start, 5))
    carried = _times({"parent": parent})
    assert _shown(lines, 2, 4, subagent=True, carried=carried) == []
    sent = [start] * bool(start) + ["work", "more", "later"]
    assert _shown(lines, subagent=True, carried=carried) == sent


def _fork(call: int, start: int) -> list[bytes]:
    """How a fork's log opens: its parent's call, dated as there, then its task."""
    ref = {"type": "fork-context-ref", "agentId": "a1", "contextLength": 19}
    spawn = {"type": "tool_use", "id": "c1", "name": "Agent", "input": {}}
    result = [{"type": "text", "text": "Fork started"}]
    started = {"type": "tool_result", "tool_use_id": "c1", "content": result}
    task = {"type": "text", "text": "<fork-boilerplate>\ntask"}
    return [
        json.dumps(ref).encode() + b"\n",
        _at(call, _assistant(spawn, "tool_use", msg_id="spawn")),
        _said([started, task], start, isSidechain=True),
    ]


def test_a_fork_started_while_off_stays_private() -> None:
    """Its parent's call at 1 was public, and so is the message it gets at 7."""
    lines = [*_fork(1, 3), _reply("work", 5), _said("more", 7), _reply("late", 8)]
    carried = _times({"parent": [1, 6]})
    assert _shown(lines, 2, 4, subagent=True, carried=carried) == []
    sent = ["", "<fork-boilerplate>\ntask", "work", "more", "late"]
    assert _shown(lines, subagent=True, carried=carried) == sent


def test_a_public_fork_sends_its_reply_and_its_parent_the_task() -> None:
    """The task shares a line with the result of the call it copies, which is held."""
    spawn = {"type": "tool_use", "id": "c1", "name": "Agent"}
    call = _assistant({**spawn, "input": {"prompt": "task"}}, "tool_use", msg_id="m")
    lead = _said("ask", 5) + _at(6, call)
    parent = project_claude_session(lead, force=True, periods=TracingPeriods((2, 4)))
    [_, step] = parent.steps
    assert step["tool_calls"][0]["arguments"] == {"prompt": "task"}
    lines = [*_fork(6, 6), _reply("work", 7), _said("more", 9), _reply("late", 9)]
    known = {"parent": (parent.carried or {})["turns"]}
    sent = ["work", "more", "late"]
    assert _shown(lines, 2, 4, subagent=True, carried=known) == sent
    whole = ["", "<fork-boilerplate>\ntask", *sent]
    assert _shown(lines, subagent=True, carried=known) == whole


def test_a_line_before_the_first_date_stays_private_once_switches_exist() -> None:
    """An undated line takes no interval of its own; a dated reply still follows
    the turns already known."""
    line = _line("user", {"content": "ask"}, timestamp=None)
    notice = _line("user", {"content": NOTICE}, timestamp=None)
    dated = [line, notice, _reply("work", 5)]
    for turns, expected in (([], []), ([3], []), ([4], ["work"])):
        carried = _times({"turns": turns})
        assert _shown(dated, 2, 4, carried=carried) == expected


def test_a_prompt_read_past_an_open_reply_does_not_let_it_out() -> None:
    """The prompt shares its line with one result, and the reply waits for another."""
    calls = [{"type": "tool_use", "id": i, "name": "Bash", "input": {}} for i in "ab"]
    message = {"id": "m", "content": calls}
    done = {"type": "tool_result", "tool_use_id": "a", "content": "late"}
    other = {**done, "tool_use_id": "b"}
    lines = [
        _said("private", 3),
        _at(5, _line("assistant", message)),
        _said([done, {"type": "text", "text": "typed"}], 6),
        _said([other], 6),
        _said("next", 7),
        _reply("answer", 8),
    ]
    assert _shown(lines, 2, 4)[-2:] == ["next", "answer"]
    assert "late" not in str(_shown(lines, 2, 4))


def test_a_repaired_history_keeps_the_open_turn_private() -> None:
    """The repair renumbers the intervals; the prompt's own time still tells."""
    first = project_claude_session(
        _said("ask", 5), periods=TracingPeriods((2, 4)), previous=None
    )
    rest = project_claude_session(
        _reply("late", 9) + _said("next", 10),
        force=True,
        periods=TracingPeriods((float("-inf"), 8)),
        previous=1,
        carried=first.carried,
    )
    assert [step["message"] for step in rest.steps] == ["next"]


def _interrupt(text: str = "[Request interrupted by user]", **event: Any) -> bytes:
    """The line Claude Code writes when the user cancels."""
    return _line("user", {"content": [{"type": "text", "text": text}]}, **event)


CUT = _line(
    "assistant",
    {"id": "msg-1", "content": [{"type": "text", "text": "word-001 word-00"}]},
    isAbortedMidStream=True,
)
REFUSED = _line(
    "user",
    {
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu-1",
                "content": "The user doesn't want to proceed",
                "is_error": True,
            }
        ]
    },
    toolDenialKind="user-rejected",
)
FOR_TOOL = "[Request interrupted by user for tool use]"


@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize(
    "cancelled",
    [
        CUT + _interrupt(interruptedMessageId="msg-1"),
        CALL + REFUSED + _interrupt(FOR_TOOL, interruptedMessageId="msg-1"),
        CALL + REFUSED + _interrupt(FOR_TOOL),
    ],
    ids=["cut-reply", "cancelled-tool", "rejected-prompt"],
)
def test_an_interrupted_reply_is_marked_aborted(cancelled: bytes, final: bool) -> None:
    """Only the reply the line ends is marked, however the file is cut."""
    after = _assistant({"type": "text", "text": "after"}, "end_turn", msg_id="msg-2")
    data = PROMPT + cancelled + PROMPT + after
    steps = _whole(data).steps
    mark = {"stop_reason": "aborted"}
    assert [step.get("extra") for step in steps] == [None, mark, None, None, None]
    ends = [at + 1 for at, byte in enumerate(data) if byte == ord("\n")]
    for end in ends:
        assert _in_pieces(data, [end], subagent=False, final=final) == steps, end
    assert _in_pieces(data, ends, subagent=False, final=final) == steps
    batched = project_claude_session(PROMPT + cancelled, batches=[["toolu-1"]])
    assert batched.steps[1]["extra"] == mark


@pytest.mark.parametrize(
    "rest",
    [
        PROMPT + _interrupt(),
        _line("user", {"content": "why [Request interrupted by user]?"}),
    ],
    ids=["no-reply-held", "quoted-in-a-prompt"],
)
def test_a_reply_nobody_cancelled_is_not_marked(rest: bytes) -> None:
    """Only a held reply is marked, and only by a line that starts with the text."""
    steps = _whole(PROMPT + ANSWER + rest).steps
    assert [step.get("extra") for step in steps] == [None] * len(steps)


def test_a_cancel_while_tracing_is_off_marks_nothing() -> None:
    """A line written while tracing is off marks nothing."""
    data = _at(0, PROMPT) + _at(1, CUT) + _at(3, _interrupt())
    periods = TracingPeriods((2, 4))
    piece = project_claude_session(data, force=True, periods=periods)
    assert [(step["source"], step.get("extra")) for step in piece.steps] == [
        ("user", None),
        ("agent", None),
    ]


def test_a_cancel_after_a_finished_tool_marks_nothing() -> None:
    """The line names the next reply, so the first is unmarked however it was sent."""
    sent, line = PROMPT + CALL + RESULT, _interrupt(interruptedMessageId="msg-2")
    held = _whole(sent + line).steps
    early = project_claude_session(sent, batches=[["toolu-1"]])
    later = project_claude_session(
        line, next_step_id=early.next_step_id, carried=early.carried, force=True
    )
    assert early.steps + later.steps == held
    assert [step.get("extra") for step in held] == [None, None, None]


CAPTURED_TASK_NOTICE = (
    "<task-notification>\n<summary>made-up stop notice</summary>\n</task-notification>"
)
CAPTURED_COMPACT = "made-up continuation summary"
CAPTURED_CLEAR = (
    "<command-name>/clear</command-name>\n"
    "<command-message>clear</command-message>\n"
    "<command-args></command-args>"
)


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        (
            CAPTURED_TASK_NOTICE,
            {
                "promptSource": "system",
                "turnOrigin": "task_notification",
                "origin": {"kind": "task-notification"},
            },
        ),
        (
            CAPTURED_COMPACT,
            {
                "isCompactSummary": True,
                "isVisibleInTranscriptOnly": True,
                "turnOrigin": "task_notification",
            },
        ),
        (CAPTURED_CLEAR, {}),
    ],
    ids=["task-notification", "compact-summary", "clear"],
)
def test_captured_claude_notices_emit_system_steps(
    text: str, extra: dict[str, Any]
) -> None:
    """Real 2.1.354 notice shapes become system steps with their text kept."""
    [step] = _whole(_line("user", {"content": text}, **extra)).steps
    assert (step["source"], step["message"]) == ("system", text)


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        (NOTICE, {}),
        ("made-up system prompt", {"promptSource": "system"}),
        ("[Request interrupted by user for tool use]", {}),
        ("<bash-stdout>made-up</bash-stdout>", {}),
        ("<local-command-stdout>made-up</local-command-stdout>", {}),
        ("   ", {}),
    ],
    ids=[
        "notice-without-prompt-source",
        "system-plain-text",
        "interrupted",
        "bash-stdout",
        "local-command-stdout",
        "whitespace-only",
    ],
)
def test_uncaptured_non_prompt_records_follow_opens_turn_as_system(
    text: str, extra: dict[str, Any]
) -> None:
    """Records with no local capture still become system steps via _opens_turn."""
    [step] = _whole(_line("user", {"content": text}, **extra)).steps
    assert (step["source"], step["message"]) == ("system", text)


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        (
            "made-up typed prompt",
            {
                "promptSource": "typed",
                "turnOrigin": "human",
                "origin": {"kind": "human"},
            },
        ),
        (
            "made-up queued prompt",
            {
                "promptSource": "queued",
                "turnOrigin": "human",
                "origin": {"kind": "human"},
                "sentAtMs": 1_000,
            },
        ),
        (
            "<command-message>made-up</command-message>\n<command-name>/made-up</command-name>",
            {"turnOrigin": "human", "origin": {"kind": "human"}},
        ),
    ],
    ids=["typed", "queued", "command-message"],
)
def test_captured_human_prompts_stay_user_steps(
    text: str, extra: dict[str, Any]
) -> None:
    """Typed, queued and slash command-message prompts remain user steps."""
    [step] = _whole(_line("user", {"content": text}, **extra)).steps
    assert (step["source"], step["message"]) == ("user", text)


def test_uncaptured_interrupt_keeps_cancel_mark_on_reply() -> None:
    """The flushed reply keeps the abort mark while the interrupt line is system."""
    data = PROMPT + CUT + _interrupt()
    steps = _whole(data).steps
    assert [(s["source"], s.get("extra")) for s in steps] == [
        ("user", None),
        ("agent", {"stop_reason": "aborted"}),
        ("system", None),
    ]


def test_stream_projector_keeps_captured_task_notice_as_user() -> None:
    """Harbor live previews (IncrementalClaudeCodeProjector) stay on user."""
    raw = _line(
        "user",
        {"content": CAPTURED_TASK_NOTICE},
        promptSource="system",
        turnOrigin="task_notification",
        origin={"kind": "task-notification"},
    ).decode()
    [step] = IncrementalClaudeCodeProjector().feed([raw], finalize=True).steps
    assert (step["source"], step["message"]) == ("user", CAPTURED_TASK_NOTICE)


def test_system_relabel_preserves_tracing_switch_gating() -> None:
    """Relabeling notices leaves kept messages, consumed offset and carried intact."""
    before_notice = _said(CAPTURED_TASK_NOTICE, 1, promptSource="system")
    after_notice = _said(CAPTURED_TASK_NOTICE, 6, promptSource="system")
    data = b"".join([_said("ask", 1), before_notice, _said("next", 5), after_notice])
    piece = project_claude_session(data, force=True, periods=TracingPeriods((2, 4)))
    assert [(s["source"], s["message"]) for s in piece.steps] == [
        ("user", "ask"),
        ("system", CAPTURED_TASK_NOTICE),
        ("user", "next"),
    ]
    assert piece.consumed == len(data)
    assert piece.carried == {
        "turns": ["1970-01-01T00:00:01.000Z", "1970-01-01T00:00:05.000Z"]
    }
