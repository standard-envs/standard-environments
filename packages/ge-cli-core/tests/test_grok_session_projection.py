"""Session pieces from made-up Grok terminal logs in the shape grok 2.0.25 writes."""

from __future__ import annotations

import itertools
import json
from typing import Any

from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY, TracingPeriods
from ge_cli_core.grok_session import (
    GrokToolResult,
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
    data = log.data + b"{broken\n[1,2]\n" + GrokLog().user("second").data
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


def _expected_from_sequence(ops: list[str], wake_after: set[int]) -> list[str]:
    """Compute expected messages directly from *ops* and *wake_after*, independently."""
    off = False
    turn_idx = 0
    turn_active = False
    turn_tainted = False
    # Records written in current turn: (msg, kind, has_result)
    written: list[tuple[str, str, bool]] = []
    emitted: set[str] = set()
    expected: list[str] = []

    def flush(final: bool) -> None:
        """Emit ready records from *written* if this turn has seen no off/on switch."""
        if off or turn_tainted or not written:
            return
        for idx, (msg, kind, answered) in enumerate(written):
            if msg in emitted:
                continue
            is_last = idx == len(written) - 1
            if kind == "user":
                ready = True
            elif not is_last:
                ready = answered or final
            else:
                ready = final
            if not ready:
                break
            emitted.add(msg)
            expected.append(msg)

    for step_i, op in enumerate(ops):
        final = False
        if op == "off":
            if not off:
                off = True
                if turn_active:
                    turn_tainted = True
        elif op == "on":
            if off:
                off = False
                if turn_active:
                    turn_tainted = True
        elif op == "prompt":
            if turn_active:
                flush(final=True)
            turn_idx += 1
            turn_active = True
            turn_tainted = off
            written = [(f"u{turn_idx}", "user", True)]
        elif op == "call":
            written.append((f"a{turn_idx}_{len(written)}", "assistant", False))
        elif op == "result":
            if not off and written and written[-1][1] == "assistant":
                msg, kind, _ = written[-1]
                written[-1] = (msg, kind, True)
        elif op == "stop":
            written.append((f"d{turn_idx}", "assistant", True))
            final = True
            if not off:
                flush(final=True)
            turn_active = False
            written = []

        if step_i in wake_after and not off and turn_active:
            flush(final=final)

    if not off and turn_active:
        flush(final=True)
    return expected


def test_off_on_every_short_sequence_and_wake_cut() -> None:
    """One rule for off/on: a turn is sent iff wholly in one on interval and marked."""

    def run_sequence(ops: list[str], wake_after: set[int]) -> list[str]:
        """Simulate *ops* with wakes at *wake_after* through project_grok_session."""
        log = GrokLog()
        boundaries: list[float] = []
        off = False
        prompts: list[tuple[int, float]] = []
        marks: list[tuple[int, float]] = []
        results: dict[str, GrokToolResult] = {}
        offset = 0
        next_step = 1
        previous: int | None = None
        sent: list[str] = []
        turn_idx = 0
        call_seq = 0
        stop_boundary: int | None = None
        t = 1.0

        for step_i, op in enumerate(ops):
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
                turn_idx += 1
                call_seq = 0
                prompts.append((len(log.data), t))
                log.user(f"u{turn_idx}")
                marks.append((len(log.data), t))
            elif op == "call":
                call_seq += 1
                cid = f"c{turn_idx}_{call_seq}"
                log.assistant(
                    _text(f"a{turn_idx}_{call_seq}"), _call(cid, "Shell", command="x")
                )
                marks.append((len(log.data), t))
            elif op == "result":
                cid = f"c{turn_idx}_{call_seq}"
                if not off:
                    results[cid] = GrokToolResult(f"r{turn_idx}_{call_seq}")
                marks.append((len(log.data), t))
            elif op == "stop":
                log.assistant(_text(f"d{turn_idx}"))
                marks.append((len(log.data), t))
                if not off:
                    stop_boundary = len(log.data)

            if step_i in wake_after and not off:
                final = stop_boundary is not None
                limit = stop_boundary - offset if stop_boundary is not None else None
                piece = project_grok_session(
                    log.data[offset:],
                    next_step_id=next_step,
                    final=final,
                    final_before=limit,
                    periods=TracingPeriods(tuple(boundaries)),
                    previous=previous,
                    results=results,
                    prompts=prompts,
                    marks=marks,
                    base_offset=offset,
                )
                sent.extend(st["message"] for st in piece.steps)
                offset += piece.consumed
                next_step = piece.next_step_id
                previous = piece.interval
                if stop_boundary is not None and offset >= stop_boundary:
                    stop_boundary = None

        if not off:
            piece = project_grok_session(
                log.data[offset:],
                next_step_id=next_step,
                final=True,
                periods=TracingPeriods(tuple(boundaries)),
                previous=previous,
                results=results,
                prompts=prompts,
                marks=marks,
                base_offset=offset,
            )
            sent.extend(st["message"] for st in piece.steps)
        return sent

    # Every (off, on) pair around a 1-round turn and a 2-round turn, cut at every point.
    for base_turn in (
        ["prompt", "call", "result", "stop"],
        ["prompt", "call", "result", "call", "result", "stop"],
    ):
        for off_pos, on_pos in itertools.combinations(range(len(base_turn) + 2), 2):
            seq = list(base_turn)
            seq.insert(off_pos, "off")
            seq.insert(on_pos, "on")
            seq.extend(["prompt", "call", "result", "stop"])
            wake_sets = [set(), set(range(len(seq)))] + [{i} for i in range(len(seq))]
            for wakes in wake_sets:
                got = run_sequence(seq, wakes)
                expected = _expected_from_sequence(seq, wakes)
                assert got == expected, (
                    f"seq={seq} wakes={wakes}: got={got} exp={expected}"
                )

    # Unmarked bytes (no prompt mark) when switch history exists are never sent.
    log = GrokLog().user("unmarked").assistant(_text("hidden"))
    piece = project_grok_session(
        log.data,
        final=True,
        periods=TracingPeriods((5.0, 10.0)),
        marks=[(len(log.data), 12.0)],
    )
    assert piece.steps == []
    assert piece.consumed == len(log.data)
