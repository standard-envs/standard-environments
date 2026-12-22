"""Session pieces from made-up Grok terminal logs in the shape grok 2.0.25 writes."""

from __future__ import annotations

import itertools
import json
from typing import Any

from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY, TracingPeriods
from ge_cli_core.grok_session import (
    GrokToolResult,
    GrokTurnEntry,
    format_grok_tool_result,
    project_grok_session,
)


class GrokLog:
    """Build made-up Grok JSONL records, including in-place assistant rewrites."""

    def __init__(self) -> None:
        """Start an empty transcript with no records."""
        self.lines: list[bytes] = []

    @property
    def data(self) -> bytes:
        """Current file bytes."""
        return b"".join(self.lines)

    def user(self, text: str) -> GrokLog:
        """Append a user record."""
        rec = {"role": "user", "message": {"content": [{"type": "text", "text": text}]}}
        self.lines.append(json.dumps(rec).encode() + b"\n")
        return self

    def assistant(self, *blocks: dict[str, Any]) -> GrokLog:
        """Append an assistant record."""
        rec = {"role": "assistant", "message": {"content": list(blocks)}}
        self.lines.append(json.dumps(rec).encode() + b"\n")
        return self

    def rewrite_last(self, *blocks: dict[str, Any]) -> GrokLog:
        """Rewrite the last assistant record in place, as grok 2.0.25 does."""
        rec = {"role": "assistant", "message": {"content": list(blocks)}}
        self.lines[-1] = json.dumps(rec).encode() + b"\n"
        return self


def _text(value: str) -> dict[str, Any]:
    """One text content block."""
    return {"type": "text", "text": value}


def _call(call_id: str, name: str, **args: Any) -> dict[str, Any]:
    """One tool_use content block."""
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def _texts(steps: list[dict[str, Any]]) -> list[str]:
    """Step messages in order."""
    return [step["message"] for step in steps]


def test_assistant_record_is_held_across_in_place_rewrite_until_stop() -> None:
    """The trailing assistant record stays held while rewritten, then joins results."""
    log = GrokLog().user("check files")
    after_user = len(log.data)
    log.assistant(_call("c1", "Read", path="a.txt"))

    mid1 = project_grok_session(log.data)
    assert (_texts(mid1.steps), mid1.consumed) == (["check files"], after_user)

    log.rewrite_last(
        _text("reading both"),
        _call("c1", "Read", path="a.txt"),
        _call("c2", "Shell", command="echo ok"),
    )
    results = {
        "c1": GrokToolResult("file text"),
        "c2": GrokToolResult("ok"),
    }
    mid2 = project_grok_session(
        log.data[after_user:], next_step_id=mid1.next_step_id, results=results
    )
    assert (mid2.steps, mid2.consumed) == ([], 0)

    log.assistant(_text("all done"))
    ended = project_grok_session(
        log.data[after_user:],
        next_step_id=mid1.next_step_id,
        final=True,
        results=results,
    )
    assert [(s["step_id"], s["source"], s["message"]) for s in ended.steps] == [
        (2, "agent", "reading both"),
        (3, "agent", "all done"),
    ]
    assert ended.steps[0]["observation"]["results"] == [
        {"source_call_id": "c1", "content": "file text"},
        {"source_call_id": "c2", "content": "ok"},
    ]
    assert ended.consumed == len(log.data) - after_user
    assert (ended.total_tokens, ended.model_name, ended.agent_version) == (
        None,
        None,
        None,
    )


def test_earlier_assistant_record_sends_mid_turn_once_followed_and_answered() -> None:
    """Once a later record exists with every call answered, send that round live."""
    log = GrokLog().user("multi round")
    after_user = len(log.data)
    log.assistant(_text("round 1"), _call("c1", "Read", path="a.txt"))
    after_r1 = len(log.data)
    log.assistant(_call("c2", "Shell", command="echo r2"))

    # Without c1's result yet, round 1 waits even though round 2 exists.
    waiting = project_grok_session(log.data[after_user:], next_step_id=2, results={})
    assert (waiting.steps, waiting.consumed) == ([], 0)

    # Once c1's result is present, round 1 sends live while round 2 stays held.
    r1_results = {"c1": GrokToolResult("r1 out")}
    live = project_grok_session(
        log.data[after_user:], next_step_id=2, results=r1_results
    )
    assert [(s["step_id"], s["message"]) for s in live.steps] == [(2, "round 1")]
    assert live.steps[0]["observation"]["results"] == [
        {"source_call_id": "c1", "content": "r1 out"}
    ]
    assert live.consumed == after_r1 - after_user

    # Round 2 rewrites in place, then final text arrives at stop.
    log.rewrite_last(_text("round 2"), _call("c2", "Shell", command="echo r2"))
    log.assistant(_text("finished"))
    rest = project_grok_session(
        log.data[after_r1:],
        next_step_id=live.next_step_id,
        final=True,
        results={"c2": GrokToolResult("r2 out")},
    )
    assert [(s["step_id"], s["message"]) for s in rest.steps] == [
        (3, "round 2"),
        (4, "finished"),
    ]
    assert rest.consumed == len(log.data) - after_r1


def test_final_before_does_not_flush_a_newer_turns_assistant_record() -> None:
    """A stop boundary from turn 1 must not flush turn 2's active assistant line."""
    log = GrokLog().user("one").assistant(_text("answer one"))
    stop_boundary = len(log.data)
    log.user("two").assistant(_call("c2", "Shell", command="sleep 5"))

    piece = project_grok_session(log.data, final=True, final_before=stop_boundary)
    assert _texts(piece.steps) == ["one", "answer one", "two"]
    assert piece.consumed == len(b"".join(log.lines[:3]))


def test_missing_result_and_unterminated_line_on_stop_vs_force() -> None:
    """Missing results use fallback at stop/force; partial lines wait unless forced."""
    log = (
        GrokLog()
        .user("ask")
        .assistant(_text("calling"), _call("c1", "Shell", command="x"))
    )
    raw = log.data.rstrip(b"\n")

    mid = project_grok_session(raw, final=True)
    assert _texts(mid.steps) == ["ask"]

    forced = project_grok_session(raw, final=True, force=True)
    assert _texts(forced.steps) == ["ask", "calling"]
    assert forced.steps[1]["observation"]["results"] == [
        {
            "source_call_id": "c1",
            "content": "[no output recorded]",
            "extra": {MISSING_RESULT_KEY: True},
        }
    ]
    assert forced.consumed == len(raw)


def test_next_user_closes_unstopped_turn_and_malformed_lines_are_skipped() -> None:
    """A later user line closes a prior turn; bad JSON lines do not halt reading."""
    log = GrokLog().user("first").assistant(_text("first reply"))
    empty_user = (
        json.dumps(
            {"role": "user", "message": {"content": [{"type": "image"}]}}
        ).encode()
        + b"\n"
    )
    data = log.data + b"{broken\n[1,2]\n" + empty_user + GrokLog().user("second").data
    piece = project_grok_session(data)
    assert _texts(piece.steps) == ["first", "first reply", "second"]
    assert piece.consumed == len(data)


def test_format_grok_tool_result_preserves_large_strings_and_decodes_bash_bytes() -> (
    None
):
    """Large string outputs stay whole; Bash byte arrays decode cleanly; errors flag."""
    big = "STARTMARK" + ("Q" * 50_000) + "ENDMARK"
    assert format_grok_tool_result(big) == (big, False)

    bash_ok = {
        "type": "Bash",
        "output": list(b"hello world\n"),
        "output_for_prompt": '{"output":"hello world\\n","exitCode":0}',
        "exit_code": 0,
    }
    assert format_grok_tool_result(bash_ok) == ("hello world", False)

    bash_err = {
        "type": "Bash",
        "output": list(b"boom\n"),
        "output_for_prompt": '{"output":"boom\\n","exitCode":2}',
        "exit_code": 2,
    }
    assert format_grok_tool_result(bash_err) == ("boom\n[exit_code] 2", True)

    read_res = {
        "type": "ReadFile",
        "FileContent": {"content": "1\u2192line one\n", "total_lines": 1},
    }
    assert format_grok_tool_result(read_res) == ("1\u2192line one\n", False)

    glob_res = {"success": {"pattern": "*.py", "files": ["a.py"], "totalFiles": 1}}
    assert format_grok_tool_result(glob_res) == (
        json.dumps(glob_res, ensure_ascii=False),
        False,
    )
    assert format_grok_tool_result(None, error="dispatch failed") == (
        "dispatch failed",
        True,
    )


def test_prompt_mark_at_user_end_twins_and_unmarked_records() -> None:
    """Prompt entry matches start..end of user line; any private twin hides it."""
    periods = TracingPeriods((5.0, 10.0))
    log = GrokLog().user("hello")
    user_end = len(log.data)

    # Finding 1: prompt entry at pos == user_end (line written before hook stat).
    piece = project_grok_session(
        log.data,
        periods=periods,
        turns=[GrokTurnEntry(user_end, 12.0, None)],
    )
    assert _texts(piece.steps) == ["hello"]
    assert piece.consumed == user_end

    # Assistant continuation reuses the entry covering offset.
    log.assistant(_text("reply"))
    cont = project_grok_session(
        log.data[user_end:],
        next_step_id=2,
        final=True,
        periods=periods,
        turns=[GrokTurnEntry(user_end, 12.0, False)],
        base_offset=user_end,
    )
    assert _texts(cont.steps) == ["reply"]

    # Two entries fitting one user record: private if either is private.
    twin = project_grok_session(
        log.data[:user_end],
        periods=periods,
        turns=[
            GrokTurnEntry(0, 7.0, True),
            GrokTurnEntry(user_end, 12.0, None),
        ],
    )
    assert twin.steps == []

    # One private entry at the boundary of two adjacent user records hides both.
    adj = GrokLog().user("u1").user("u2")
    mid = len(adj.lines[0])
    both = project_grok_session(
        adj.data,
        periods=periods,
        turns=[GrokTurnEntry(mid, 7.0, True)],
    )
    assert both.steps == []

    # User record with no entry: private if ever switched, sent if never switched.
    assert project_grok_session(log.data, final=True, periods=periods).steps == []
    assert _texts(project_grok_session(log.data, final=True).steps) == [
        "hello",
        "reply",
    ]


def test_every_order_up_to_length_six_against_single_plain_rule() -> None:
    """Every order of prompt, assistant, result, Stop, off and on up to length 6:
    a step is sent iff tracing was on without a switch from its prompt to Stop/send."""
    from bisect import bisect_right

    ops_pool = ("prompt", "assistant", "result", "stop", "off", "on")

    def run_and_check(seq: tuple[str, ...]) -> None:
        """Execute *seq* step by step and assert against the independent plain rule."""
        log = GrokLog()
        boundaries: list[float] = []
        off = False
        turns: list[GrokTurnEntry] = []
        results: dict[str, GrokToolResult] = {}
        offset = 0
        next_step = 1
        sent: list[str] = []

        turn_num = 0
        call_num = 0
        open_prompt_t: float | None = None
        open_records: list[tuple[str, bool, bool]] = []
        emitted: set[str] = set()
        expected: list[str] = []
        pending_stop_at: int | None = None
        t = 0.0

        def on_without_switch(start_t: float, end_t: float) -> bool:
            """True iff tracing was on at start_t with no switch in [start_t, end_t]."""
            i0 = bisect_right(boundaries, start_t)
            i1 = bisect_right(boundaries, end_t)
            return i0 == i1 and i0 % 2 == 0

        for op in seq:
            t += 1.0
            if op == "off":
                if not off:
                    off = True
                    boundaries.append(t)
            elif op == "on":
                if off:
                    off = False
                    boundaries.append(t)
            elif op == "prompt":
                if (
                    open_prompt_t is not None
                    and open_records
                    and not off
                    and on_without_switch(open_prompt_t, t)
                ):
                    for msg, _, _ in open_records:
                        if msg not in emitted:
                            emitted.add(msg)
                            expected.append(msg)
                turn_num += 1
                call_num = 0
                open_prompt_t = t
                pos = len(log.data)
                p_iv = bisect_right(boundaries, t)
                turns.append(GrokTurnEntry(pos, t, True if p_iv % 2 == 1 else None))
                log.user(f"u{turn_num}")
                open_records = [(f"u{turn_num}", True, True)]
            elif op == "assistant":
                if open_prompt_t is None:
                    continue
                call_num += 1
                cid = f"c{turn_num}_{call_num}"
                log.assistant(
                    _text(f"a{turn_num}_{call_num}"), _call(cid, "Shell", command="x")
                )
                open_records.append((f"a{turn_num}_{call_num}", False, False))
            elif op == "result":
                if open_prompt_t is None or call_num == 0:
                    continue
                cid = f"c{turn_num}_{call_num}"
                if not off:
                    results[cid] = GrokToolResult(f"r{turn_num}_{call_num}")
                    for i, (m, is_u, _) in enumerate(open_records):
                        if m == f"a{turn_num}_{call_num}":
                            open_records[i] = (m, is_u, True)
            elif op == "stop":
                if open_prompt_t is None:
                    continue
                if turns and turns[-1].private is None:
                    p_iv = bisect_right(boundaries, turns[-1].prompt_ts)
                    s_iv = bisect_right(boundaries, t)
                    turns[-1] = GrokTurnEntry(
                        turns[-1].pos,
                        turns[-1].prompt_ts,
                        not (p_iv == s_iv and p_iv % 2 == 0),
                    )
                if not off:
                    pending_stop_at = len(log.data)
                    if on_without_switch(open_prompt_t, t):
                        for msg, _, _ in open_records:
                            if msg not in emitted:
                                emitted.add(msg)
                                expected.append(msg)
                open_prompt_t = None
                open_records = []

            if not off and log.data[offset:]:
                final = pending_stop_at is not None
                limit = (
                    pending_stop_at - offset if pending_stop_at is not None else None
                )
                piece = project_grok_session(
                    log.data[offset:],
                    next_step_id=next_step,
                    final=final,
                    final_before=limit,
                    periods=TracingPeriods(tuple(boundaries)),
                    results=results,
                    turns=turns,
                    base_offset=offset,
                )
                sent.extend(st["message"] for st in piece.steps)
                offset += piece.consumed
                next_step = piece.next_step_id
                if pending_stop_at is not None and offset >= pending_stop_at:
                    pending_stop_at = None
                if open_prompt_t is not None and on_without_switch(open_prompt_t, t):
                    for idx, (msg, is_u, answered) in enumerate(open_records):
                        if msg in emitted:
                            continue
                        is_last = idx == len(open_records) - 1
                        if is_u or (not is_last and answered):
                            emitted.add(msg)
                            expected.append(msg)
                        else:
                            break

        assert sent == expected, f"seq={seq}: got={sent} expected={expected}"

    for length in range(1, 7):
        for seq in itertools.product(ops_pool, repeat=length):
            if "prompt" not in seq:
                continue
            run_and_check(seq)
