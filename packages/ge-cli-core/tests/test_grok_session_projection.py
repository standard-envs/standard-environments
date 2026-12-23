"""Session pieces from made-up Grok terminal logs in the shape grok 2.0.25 writes."""

from __future__ import annotations

import itertools
import json
from typing import Any

import pytest

from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY, TracingPeriods
from ge_cli_core.grok_session import (
    GrokToolResult,
    GrokTurnEntry,
    format_grok_tool_result,
    last_grok_user_start,
    project_grok_session,
    record_turn_event,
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


def test_next_prompt_waits_for_delayed_result_until_stop() -> None:
    """A later prompt can precede the result hook for the previous turn."""
    log = GrokLog().user("first")
    after_user = len(log.data)
    log.assistant(_call("c1", "Read", path="a.txt")).assistant(_text("done"))
    stop_boundary = len(log.data)
    log.user("second")

    waiting = project_grok_session(log.data)
    assert (_texts(waiting.steps), waiting.consumed) == (["first"], after_user)
    unread = log.data[waiting.consumed :]
    joined = project_grok_session(
        unread,
        next_step_id=waiting.next_step_id,
        results={"c1": GrokToolResult("late")},
    )
    assert _texts(joined.steps) == ["", "done", "second"]
    assert joined.steps[0]["observation"]["results"] == [
        {"source_call_id": "c1", "content": "late"}
    ]
    assert joined.consumed == len(unread)

    stopped = project_grok_session(
        unread, final=True, final_before=stop_boundary - after_user
    )
    assert stopped.steps[0]["observation"]["results"][0]["extra"][MISSING_RESULT_KEY]
    assert stopped.consumed == len(unread)


def test_earlier_stop_does_not_finalize_open_queued_turn() -> None:
    """A Stop for Turn 1 must not finalize a queued Turn 2 whose stop_ts is None."""
    log = GrokLog().user("first").assistant(_text("done 1"))
    t2_pos = len(log.data)
    log.user("second")
    after_t2_user = len(log.data)
    log.assistant(_text("calling"), _call("c2", "Read", path="a.txt"))
    turns = [GrokTurnEntry(0, 10.0, 20.0), GrokTurnEntry(t2_pos, 21.0, None)]

    piece = project_grok_session(
        log.data, final=True, final_before=len(log.data), turns=turns
    )
    assert _texts(piece.steps) == ["first", "done 1", "second"]
    assert piece.consumed == after_t2_user

    # Once c2's result and Turn 2's Stop arrive, Turn 2 emits with its real output.
    log.assistant(_text("done 2"))
    rest = project_grok_session(
        log.data[piece.consumed :],
        next_step_id=piece.next_step_id,
        final=True,
        final_before=len(log.data) - piece.consumed,
        results={"c2": GrokToolResult("real c2 output")},
        turns=[GrokTurnEntry(0, 10.0, 20.0), GrokTurnEntry(t2_pos, 21.0, 30.0)],
        base_offset=piece.consumed,
        carried=piece.carried,
    )
    assert _texts(rest.steps) == ["calling", "done 2"]
    assert rest.steps[0]["observation"]["results"] == [
        {"source_call_id": "c2", "content": "real c2 output"}
    ]
    assert rest.consumed == len(log.data) - piece.consumed


def test_private_call_does_not_block_the_next_visible_prompt() -> None:
    """A tool used while tracing was off has no saved result to wait for."""
    log = GrokLog().user("private").assistant(_call("c1", "Read", path="a.txt"))
    turns = [GrokTurnEntry(0, 6.0, 8.0), GrokTurnEntry(len(log.data), 12.0)]
    log.user("visible")
    piece = project_grok_session(
        log.data, periods=TracingPeriods((5.0, 10.0)), turns=turns
    )
    assert (_texts(piece.steps), piece.consumed) == (["visible"], len(log.data))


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
    """Prompt entry matches start..end of user line; unmarked trailing user is held."""
    periods = TracingPeriods((5.0, 10.0))
    log = GrokLog().user("hello")
    user_end = len(log.data)

    # Prompt entry at pos == user_end (line written before hook stat).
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
        turns=[GrokTurnEntry(user_end, 12.0, 14.0)],
        base_offset=user_end,
    )
    assert _texts(cont.steps) == ["reply"]

    # Two entries fitting one user record: private if either is private.
    twin = project_grok_session(
        log.data[:user_end],
        periods=periods,
        turns=[
            GrokTurnEntry(0, 7.0, 8.0),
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
        turns=[GrokTurnEntry(mid, 7.0, 8.0)],
    )
    assert both.steps == []

    # Trailing user record with no entry and past switch is held until force.
    held = project_grok_session(log.data, final=True, periods=periods)
    assert (held.steps, held.consumed) == ([], 0)
    forced = project_grok_session(log.data, final=True, force=True, periods=periods)
    assert (forced.steps, forced.consumed) == ([], len(log.data))
    assert _texts(project_grok_session(log.data, final=True).steps) == [
        "hello",
        "reply",
    ]


def test_every_order_up_to_length_six_with_real_record_turn_event_and_swaps() -> None:
    """Every order of prompt, assistant, result, Stop, off and on up to length 6,
    calling real record_turn_event (in order and with Stop/prompt swaps)."""
    from bisect import bisect_right

    ops_pool = ("prompt", "assistant", "result", "stop", "off", "on")

    def decode(raw: list[list[Any]]) -> list[GrokTurnEntry]:
        """Decode row['turns'] entries into GrokTurnEntry objects."""
        return [GrokTurnEntry(int(e[0]), float(e[1]), e[2]) for e in raw]

    def run_and_check(seq: tuple[str, ...], *, swap_stop_prompt: bool = False) -> None:
        """Execute *seq* through real record_turn_event + project_grok_session."""
        log = GrokLog()
        boundaries: list[float] = []
        off = False
        row: dict[str, Any] = {}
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
        held: list[str] = []
        pending_stop_at: int | None = None
        deferred_stop_ts: float | None = None
        t = 0.0

        def on_without_switch(start_t: float, end_t: float) -> bool:
            """True iff tracing was on at start_t with no switch in [start_t, end_t]."""
            i0 = bisect_right(boundaries, start_t)
            i1 = bisect_right(boundaries, end_t)
            return i0 == i1 and i0 % 2 == 0

        for idx_op, op in enumerate(seq):
            t += 1.0
            if op == "off":
                if not off:
                    off = True
                    boundaries.append(t)
                    held.clear()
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
                    # Each result in this sequence belongs to the current turn.
                    # Once a prompt overtakes an unanswered call, wait for Stop.
                    for msg, _, answered in open_records:
                        if msg in emitted:
                            continue
                        if held or not answered:
                            held.append(msg)
                        else:
                            emitted.add(msg)
                            expected.append(msg)
                turn_num += 1
                call_num = 0
                open_prompt_t = t
                pos = len(log.data)
                record_turn_event(
                    row, {"kind": "UserPromptSubmit", "ts": t, "pos": pos}
                )
                if deferred_stop_ts is not None:
                    record_turn_event(row, {"kind": "Stop", "ts": deferred_stop_ts})
                    deferred_stop_ts = None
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
                next_is_prompt = idx_op + 1 < len(seq) and seq[idx_op + 1] == "prompt"
                if swap_stop_prompt and next_is_prompt:
                    deferred_stop_ts = t
                else:
                    record_turn_event(row, {"kind": "Stop", "ts": t})
                if not off:
                    pending_stop_at = len(log.data)
                    expected.extend(held)
                    held.clear()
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
                    turns=decode(row.get("turns", [])),
                    base_offset=offset,
                )
                sent.extend(st["message"] for st in piece.steps)
                consumed_slice = log.data[offset : offset + piece.consumed]
                offset += piece.consumed
                next_step = piece.next_step_id
                if (
                    piece.consumed
                    and (rel := last_grok_user_start(consumed_slice)) is not None
                ):
                    cutoff = offset - len(consumed_slice) + rel
                    row["turns"] = [e for e in row.get("turns", []) if e[0] >= cutoff]
                if pending_stop_at is not None and offset >= pending_stop_at:
                    pending_stop_at = None
                if (
                    not held
                    and open_prompt_t is not None
                    and on_without_switch(open_prompt_t, t)
                ):
                    for idx, (msg, is_u, answered) in enumerate(open_records):
                        if msg in emitted:
                            continue
                        is_last = idx == len(open_records) - 1
                        if is_u or (not is_last and answered):
                            emitted.add(msg)
                            expected.append(msg)
                        else:
                            break

        if swap_stop_prompt:
            assert set(sent) <= set(expected), (
                f"swapped seq={seq}: sent={sent} exceeds expected={expected}"
            )
        else:
            assert sent == expected, f"seq={seq}: got={sent} expected={expected}"

    for length in range(1, 7):
        for seq in itertools.product(ops_pool, repeat=length):
            if "prompt" not in seq:
                continue
            run_and_check(seq)
            if length <= 5 and any(
                seq[i] == "stop" and seq[i + 1] == "prompt" for i in range(len(seq) - 1)
            ):
                run_and_check(seq, swap_stop_prompt=True)


def test_adjacent_unmarked_user_1f_and_mirror_do_not_borrow_mark() -> None:
    """One entry speaks for one prompt across adjacent user records (1f, mirror,
    back-to-back marked start/end combos, U0/U1/U2 whole, and U1+A1+U2)."""
    periods = TracingPeriods((5.0, 10.0))

    # 1f: unmarked bare U1 followed by dated U2/A2 whose mark sits at len(U1).
    log_1f = GrokLog().user("u1").user("u2").assistant(_text("a2"))
    u1_end = len(log_1f.lines[0])
    u2_end = u1_end + len(log_1f.lines[1])
    t2 = [GrokTurnEntry(u1_end, 12.0, 13.0)]
    held_1f = project_grok_session(log_1f.data, final=True, periods=periods, turns=t2)
    assert (held_1f.steps, held_1f.consumed) == ([], 0)
    forced_1f = project_grok_session(
        log_1f.data, final=True, force=True, periods=periods, turns=t2
    )
    assert (forced_1f.steps, forced_1f.consumed) == ([], len(log_1f.data))
    # Without switch history, everything is sent.
    no_sw = project_grok_session(log_1f.data, final=True, turns=t2)
    assert _texts(no_sw.steps) == ["u1", "u2", "a2"]
    # Followed by a later marked U3/A3: U1/U2/A2 skipped, U3/A3 sent.
    t3_pos = len(log_1f.data)
    log_1f.user("u3").assistant(_text("a3"))
    after_1f = project_grok_session(
        log_1f.data,
        final=True,
        periods=periods,
        turns=[*t2, GrokTurnEntry(t3_pos, 14.0, 15.0)],
    )
    assert _texts(after_1f.steps) == ["u3", "a3"]

    # Mirror (single read): U1 marked at its end and public, off, U2 hook not here yet.
    mirror = GrokLog().user("u1").user("u2")
    e1_pub = GrokTurnEntry(u1_end, 1.0, 2.0)
    held_m = project_grok_session(mirror.data, periods=periods, turns=[e1_pub])
    assert (held_m.steps, held_m.consumed) == ([], 0)
    # Private U2 entry arrives (at start or end): nothing of U2 is sent.
    for pos2 in (u1_end, u2_end):
        priv_m = project_grok_session(
            mirror.data,
            periods=periods,
            turns=[e1_pub, GrokTurnEntry(pos2, 6.0, None)],
        )
        assert "u2" not in _texts(priv_m.steps)
    # Public U2 entry arrives (at start or end): both U1 and U2 are sent.
    for pos2 in (u1_end, u2_end):
        pub_m = project_grok_session(
            mirror.data,
            periods=periods,
            turns=[e1_pub, GrokTurnEntry(pos2, 12.0, None)],
        )
        assert _texts(pub_m.steps) == ["u1", "u2"]

    # Two prompts back to back, both marked, at all four (start/end) pairs: both sent.
    for p1, p2 in (
        (0, u1_end),
        (0, u2_end),
        (u1_end, u1_end),
        (u1_end, u2_end),
    ):
        both = project_grok_session(
            mirror.data,
            periods=periods,
            turns=[GrokTurnEntry(p1, 11.0, 12.0), GrokTurnEntry(p2, 13.0, 14.0)],
        )
        assert _texts(both.steps) == ["u1", "u2"]

    # U0, U1, U2 whole: U0 & U1 marked at ends; U2 missing -> none, public -> all 3,
    # private -> U2 never sent.
    tri = GrokLog().user("u0").user("u1").user("u2")
    e0_end = len(tri.lines[0])
    e1_end = e0_end + len(tri.lines[1])
    e2_end = len(tri.data)
    base_two = [GrokTurnEntry(e0_end, 1.0, 2.0), GrokTurnEntry(e1_end, 3.0, 4.0)]
    tri_miss = project_grok_session(tri.data, periods=periods, turns=base_two)
    assert (tri_miss.steps, tri_miss.consumed) == ([], 0)
    for pos2 in (e1_end, e2_end):
        tri_pub = project_grok_session(
            tri.data,
            periods=periods,
            turns=[*base_two, GrokTurnEntry(pos2, 12.0, 13.0)],
        )
        assert _texts(tri_pub.steps) == ["u0", "u1", "u2"]
        tri_priv = project_grok_session(
            tri.data,
            periods=periods,
            turns=[*base_two, GrokTurnEntry(pos2, 6.0, 7.0)],
        )
        assert "u2" not in _texts(tri_priv.steps)

    # U1, A1, then dated U2: reply breaks the run, so U2 is sent.
    sep = GrokLog().user("u1").assistant(_text("a1"))
    sep_end = len(sep.data)
    sep.user("u2")
    got = project_grok_session(
        sep.data,
        periods=periods,
        turns=[GrokTurnEntry(sep_end, 12.0, None)],
    )
    assert _texts(got.steps) == ["u2"]
    assert got.carried is not None and "turns" not in got.carried

    # Consuming 0 bytes returns carried marks and extra keys unchanged; offset 0 drops
    # stale marks while preserving other keys.
    kept = project_grok_session(
        mirror.data[u1_end:],
        periods=periods,
        base_offset=u1_end,
        carried={"last_user_pos": 0, "user_run": [0, u1_end, 1], "other": "keep"},
    )
    assert kept.consumed == 0
    assert kept.carried == {
        "last_user_pos": 0,
        "user_run": [0, u1_end, 1],
        "other": "keep",
    }
    fresh = project_grok_session(
        mirror.data[:u1_end],
        periods=periods,
        base_offset=0,
        carried={"last_user_pos": 99, "user_run": [0, 99, 2], "other": "keep"},
    )
    assert fresh.consumed == 0
    assert fresh.carried == {"other": "keep"}


def test_every_order_adjacent_prompts_missing_hook_and_splits() -> None:
    """Every order of start/end/missing prompts, assistant, stop, off and on up to
    length 4 (plus key length-5 switch orders): whole and split match the order."""
    from bisect import bisect_right

    ops_pool = ("p_start", "p_end", "p_miss", "asst", "stop", "off", "on")

    def decode(raw: list[list[Any]]) -> list[GrokTurnEntry]:
        """Decode row['turns'] entries into GrokTurnEntry objects."""
        return [GrokTurnEntry(int(e[0]), float(e[1]), e[2]) for e in raw]

    def entry_public(entry: GrokTurnEntry, bounds: tuple[float, ...]) -> bool:
        """Whether *entry* stays within one even (on) interval of *bounds*."""
        idx = bisect_right(bounds, entry.prompt_ts)
        if idx % 2 == 1:
            return False
        return not (
            idx < len(bounds)
            and (entry.stop_ts is None or bounds[idx] <= entry.stop_ts)
        )

    def expected_from_order(
        records: list[tuple[str, str, int, int]],
        turns: list[GrokTurnEntry],
        bounds: tuple[float, ...],
    ) -> list[str]:
        """Derive expected whole-read messages from record spans and turn entries."""
        if not bounds:
            return [msg for _, msg, _, _ in records]
        out: list[str] = []
        i = 0
        while i < len(records):
            if records[i][0] != "user":
                i += 1
                continue
            j = i
            while j + 1 < len(records) and records[j + 1][0] == "user":
                j += 1
            run_start, run_end = records[i][2], records[j][3]
            run_count = j - i + 1
            enough = sum(1 for e in turns if run_start <= e.pos <= run_end) >= run_count
            # Trailing replies belong to the last user record of the run.
            k = j + 1
            while k < len(records) and records[k][0] == "assistant":
                k += 1
            if enough:
                for u_idx in range(i, j + 1):
                    _, msg, u_s, u_e = records[u_idx]
                    touched = [e for e in turns if u_s <= e.pos <= u_e]
                    ok = bool(touched) and all(entry_public(e, bounds) for e in touched)
                    if ok:
                        out.append(msg)
                        if u_idx == j:
                            out.extend(m for _, m, _, _ in records[j + 1 : k])
            i = k
        return out

    def check_seq(seq: tuple[str, ...]) -> None:
        """Run *seq* live, whole, and split at every record boundary."""
        log = GrokLog()
        bounds: list[float] = []
        off = False
        row: dict[str, Any] = {}
        recs: list[tuple[str, str, int, int]] = []
        turn_missing: dict[str, bool] = {}
        turn_prompt_ts: dict[str, float | None] = {}
        turn_stop_ts: dict[str, float | None] = {}
        cur_turn: str | None = None
        live_off = 0
        live_carried: dict[str, Any] | None = None
        live_step = 1
        t = 0.0
        n_turn = 0
        n_asst = 0

        for op in seq:
            t += 1.0
            if op == "off":
                if not off:
                    off = True
                    bounds.append(t)
            elif op == "on":
                if off:
                    off = False
                    bounds.append(t)
            elif op in ("p_start", "p_end", "p_miss"):
                n_turn += 1
                msg = f"u{n_turn}"
                cur_turn = msg
                start_b = len(log.data)
                if op == "p_start":
                    record_turn_event(
                        row, {"kind": "UserPromptSubmit", "ts": t, "pos": start_b}
                    )
                log.user(msg)
                end_b = len(log.data)
                if op == "p_end":
                    record_turn_event(
                        row, {"kind": "UserPromptSubmit", "ts": t, "pos": end_b}
                    )
                recs.append(("user", msg, start_b, end_b))
                turn_missing[msg] = op == "p_miss"
                turn_prompt_ts[msg] = None if op == "p_miss" else t
                turn_stop_ts[msg] = None
            elif op == "asst":
                if cur_turn is None:
                    continue
                n_asst += 1
                msg = f"a{n_turn}_{n_asst}"
                start_b = len(log.data)
                log.assistant(_text(msg))
                end_b = len(log.data)
                recs.append(("assistant", msg, start_b, end_b))
                turn_missing[msg] = turn_missing[cur_turn]
                turn_prompt_ts[msg] = turn_prompt_ts[cur_turn]
                turn_stop_ts[msg] = turn_stop_ts[cur_turn]
            elif op == "stop":
                record_turn_event(row, {"kind": "Stop", "ts": t})
                if cur_turn is not None and not turn_missing[cur_turn]:
                    turn_stop_ts[cur_turn] = t

            if not off and log.data[live_off:]:
                cur_bounds = tuple(bounds)
                piece = project_grok_session(
                    log.data[live_off:],
                    next_step_id=live_step,
                    final=op == "stop",
                    periods=TracingPeriods(cur_bounds),
                    turns=decode(row.get("turns", [])),
                    base_offset=live_off,
                    carried=live_carried,
                )
                if cur_bounds:
                    for st in piece.steps:
                        m = st["message"]
                        assert not turn_missing[m], (
                            f"live leaked missing-hook {m} in {seq}"
                        )
                if piece.consumed:
                    live_off += piece.consumed
                    live_carried = piece.carried
                    live_step = piece.next_step_id

        if not recs:
            return
        final_bounds = tuple(bounds)
        final_turns = decode(row.get("turns", []))
        periods = TracingPeriods(final_bounds)
        want = expected_from_order(recs, final_turns, final_bounds)

        # Whole read must match order expectation.
        whole = project_grok_session(
            log.data, force=True, periods=periods, turns=final_turns
        )
        whole_msgs = [s["message"] for s in whole.steps]
        assert whole_msgs == want, f"whole mismatch for {seq}: {whole_msgs} != {want}"

        # Record-by-record split read with causal turns up to each record.
        rec_turn_counts: list[int] = []
        turns_so_far = 0
        # Map each appended record to how many turn entries existed when it wrote.
        t_idx = 0
        for kind, _, _, r_e in recs:
            if kind == "user":
                while t_idx < len(final_turns) and final_turns[t_idx].pos <= r_e:
                    # Entries at r_s or r_e belong to this prompt only if not a later
                    # prompt's start; match by causal order (one entry per non-missing).
                    if not turn_missing[recs[len(rec_turn_counts)][1]]:
                        turns_so_far += 1
                        t_idx += 1
                    break
            rec_turn_counts.append(turns_so_far)

        split_msgs: list[str] = []
        off_s = 0
        carried_s: dict[str, Any] | None = None
        step_s = 1
        acc = b""
        for idx, line in enumerate(log.lines):
            acc += line
            turns_now = (
                final_turns
                if "p_miss" not in seq
                else final_turns[: rec_turn_counts[idx]]
            )
            piece = project_grok_session(
                acc[off_s:],
                next_step_id=step_s,
                force=(idx == len(log.lines) - 1),
                periods=periods,
                turns=turns_now,
                base_offset=off_s,
                carried=carried_s,
            )
            split_msgs.extend(s["message"] for s in piece.steps)
            if piece.consumed:
                off_s += piece.consumed
                carried_s = piece.carried
                step_s = piece.next_step_id
        if "p_miss" not in seq:
            assert split_msgs == whole_msgs, (
                f"split!=whole for {seq}: split={split_msgs} whole={whole_msgs}"
            )
        elif final_bounds:
            for m in split_msgs:
                assert not turn_missing[m], f"split leaked missing-hook {m} in {seq}"

        # Also test a first read before any switch followed by a post-switch read.
        if final_bounds and "p_miss" in seq and len(log.lines) >= 2:
            for cut in range(1, len(log.lines)):
                pre_bytes = b"".join(log.lines[:cut])
                pre_turns = final_turns[: rec_turn_counts[cut - 1]]
                p1 = project_grok_session(
                    pre_bytes,
                    periods=TracingPeriods(),
                    turns=pre_turns,
                )
                off_p = p1.consumed
                p2 = project_grok_session(
                    log.data[off_p:],
                    next_step_id=p1.next_step_id,
                    force=True,
                    periods=periods,
                    turns=final_turns,
                    base_offset=off_p,
                    carried=p1.carried,
                )
                for st in p2.steps:
                    m = st["message"]
                    assert not turn_missing[m], (
                        f"pre-switch split cut={cut} leaked {m} in {seq}"
                    )

    for length in range(1, 5):
        for seq in itertools.product(ops_pool, repeat=length):
            if not any(op in seq for op in ("p_start", "p_end", "p_miss")):
                continue
            check_seq(seq)
    # Key length-5/6 switch orders: split mirror and pre-switch read before A2.
    for first in ("p_start", "p_end"):
        for second in ("p_miss", "p_start", "p_end"):
            check_seq((first, "stop", "off", second, "on"))
            check_seq((first, "off", second, "on", "asst"))
            check_seq((first, "stop", second, "off", "asst", "on"))
            check_seq((first, "stop", second, "off", "asst", "asst"))


def _marked(steps: list[dict[str, Any]]) -> list[str]:
    """The messages of the steps the reader marked cancelled."""
    aborted = {"stop_reason": "aborted"}
    return [step["message"] for step in steps if step.get("extra") == aborted]


def _cancelled_log(*reply: dict[str, Any]) -> tuple[GrokLog, int]:
    """A finished turn, then a prompt with *reply*; and that prompt's position."""
    log = GrokLog().user("first").assistant(_text("done"))
    pos = len(log.data)
    return log.user("second").assistant(*reply), pos


@pytest.mark.parametrize(
    ("reply", "answered", "marked"),
    [
        ((_text("part"),), (), ["part"]),
        ((_text("run"), _call("c1", "Shell")), (), ["run"]),
        ((_text("run"), _call("c1", "Shell"), _call("c2", "Read")), ("c1",), ["run"]),
        ((_text("run"), _call("c1", "Shell")), ("c1",), []),
    ],
    ids=["cut text", "running call", "one of two calls", "finished call"],
)
def test_a_cancelled_reply_is_marked_aborted(
    reply: tuple[dict[str, Any], ...], answered: tuple[str, ...], marked: list[str]
) -> None:
    """A cancel marks a reply it cut, or with a call lacking a result; no other."""
    log, pos = _cancelled_log(*reply)
    turns = [GrokTurnEntry(0, 1.0, 2.0, "p1"), GrokTurnEntry(pos, 3.0, 5.0, "p2")]
    results = {cid: GrokToolResult("ok") for cid in answered}
    piece = project_grok_session(
        log.data, final=True, turns=turns, results=results, cancels={"p2": 5.0}
    )
    assert len(piece.steps) == 4
    assert _marked(piece.steps) == marked


@pytest.mark.parametrize(
    ("entry", "cancels"),
    [
        ((3.0, 4.0, "p2"), {"p2": 5.0}),
        ((3.0, 5.0, "p2"), {"other": 5.0}),
        ((3.0, 5.0, None), {"p2": 5.0}),
        ((3.0, 5.0, "p2"), None),
    ],
    ids=["finished before the cancel", "another prompt", "no prompt id", "no cancel"],
)
def test_a_cancel_that_is_not_this_replys_marks_nothing(
    entry: tuple[float, float, str | None], cancels: dict[str, float] | None
) -> None:
    """Ctrl+C during a slow Stop hook, or another turn's cancel, labels no reply."""
    log, pos = _cancelled_log(_text("part"))
    turns = [GrokTurnEntry(0, 1.0, 2.0, "p1"), GrokTurnEntry(pos, *entry)]
    piece = project_grok_session(log.data, final=True, turns=turns, cancels=cancels)
    assert (len(piece.steps), _marked(piece.steps)) == (4, [])


def _queued_log() -> tuple[GrokLog, int, list[GrokTurnEntry]]:
    """A cut reply, then a queued prompt and its reply; neither turn closed yet."""
    log = GrokLog().user("first").assistant(_text("part"))
    pos = len(log.data)
    log.user("queued").assistant(_text("next"))
    return log, pos, [GrokTurnEntry(0, 1.0, None, "p1")]


def test_a_queued_prompt_releases_the_cut_reply_already_marked() -> None:
    """A cancel counts before its wake closes the turn, in whole and split reads."""
    log, pos, turns = _queued_log()
    turns.append(GrokTurnEntry(pos, 3.0, None, "p2"))
    whole = project_grok_session(log.data, turns=turns, cancels={"p1": 2.0})
    assert _marked(whole.steps) == ["part"]

    held = project_grok_session(
        log.data[: len(log.lines[0] + log.lines[1])], turns=turns, cancels={"p1": 2.0}
    )
    assert _texts(held.steps) == ["first"]
    rest = project_grok_session(
        log.data[held.consumed :],
        next_step_id=held.next_step_id,
        base_offset=held.consumed,
        carried=held.carried,
        turns=turns,
        cancels={"p1": 2.0},
    )
    assert held.steps + rest.steps == whole.steps


def test_a_cancel_after_the_reply_was_sent_changes_nothing() -> None:
    """A late report never marks the reply that follows the one already sent."""
    log, pos, turns = _queued_log()
    turns.append(GrokTurnEntry(pos, 3.0, None, "p2"))
    sent = project_grok_session(log.data, turns=turns)
    assert (_texts(sent.steps), _marked(sent.steps)) == (
        ["first", "part", "queued"],
        [],
    )
    turns[1] = GrokTurnEntry(pos, 3.0, 9.0, "p2")
    later = project_grok_session(
        log.data[sent.consumed :],
        final=True,
        next_step_id=sent.next_step_id,
        base_offset=sent.consumed,
        carried=sent.carried,
        turns=turns,
        cancels={"p1": 2.0},
    )
    assert (_texts(later.steps), _marked(later.steps)) == (["next"], [])


@pytest.mark.parametrize("prompt", ["p1", None, "", 7])
def test_turn_entries_keep_the_prompt_id_when_it_is_text(prompt: Any) -> None:
    """A Stop closes entries with and without an id; an unusable id is left out."""
    row: dict[str, Any] = {}
    record_turn_event(
        row, {"kind": "UserPromptSubmit", "ts": 1.0, "pos": 0, "prompt": prompt}
    )
    assert record_turn_event(row, {"kind": "Stop", "ts": 2.0})
    extra = ["p1"] if prompt == "p1" else []
    assert row["turns"] == [[0, 1.0, 2.0, *extra]]
