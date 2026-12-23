"""Made-up Antigravity logs project to independent ordered workflow steps."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import product
from typing import Any

import pytest

from ge_cli_core.antigravity_session import project_antigravity_session
from ge_cli_core.claude_code_projection import MISSING_RESULT_KEY, TracingPeriods


def record(kind: str, text: str, **fields: Any) -> bytes:
    """Encode one invented record in the captured transcript shape."""
    return (
        json.dumps(
            {
                "type": kind,
                "content": text,
                "created_at": "2026-12-22T10:00:00Z",
                "status": "DONE",
                "source": "fixture",
                "step_index": 1,
                **fields,
            }
        )
        + "\n"
    ).encode()


def test_tools_and_results_remain_independent_complete_steps() -> None:
    """An unlinked result must not be attached to either of two made-up calls."""
    log = b"".join(
        [
            record("USER_INPUT", "question"),
            record(
                "PLANNER_RESPONSE",
                "working",
                model="made-up-model",
                thinking="thinking",
                input_tokens=12,
                output_tokens=7,
                cache_read_tokens=3,
                tool_calls=[
                    {"name": "read_file", "args": {"path": "a"}},
                    {"name": "read_file", "args": {"path": "b"}},
                ],
            ),
            record("GENERIC", "file contents", status="RUNNING"),
            record("SYSTEM_MESSAGE", "background finished"),
        ]
    )
    result = project_antigravity_session(log)
    assert [step["message"] for step in result.steps] == [
        "question",
        "working",
        "file contents",
        "background finished",
    ]
    assert [step["source"] for step in result.steps] == [
        "user",
        "agent",
        "system",
        "system",
    ]
    assert len(result.steps[1]["tool_calls"]) == 2
    assert [r["extra"] for r in result.steps[1]["observation"]["results"]] == [
        {MISSING_RESULT_KEY: True},
        {MISSING_RESULT_KEY: True},
    ]
    assert result.steps[2]["extra"]["status"] == "RUNNING"
    assert result.steps[1]["metrics"]["prompt_tokens"] == 15
    assert result.steps[1]["metrics"]["completion_tokens"] == 7
    assert result.total_tokens == 22
    assert result.consumed == len(log)


def test_partial_record_waits_for_its_rest_without_repeating_previous_step() -> None:
    """A partial JSON line is not projected or counted in the saved cursor."""
    first = record("USER_INPUT", "question")
    second = record("PLANNER_RESPONSE", "answer")
    part = project_antigravity_session(first + second[:-8])
    assert [step["message"] for step in part.steps] == ["question"]
    assert part.consumed == len(first)
    rest = project_antigravity_session(second, next_step_id=part.next_step_id)
    assert [(step["step_id"], step["message"]) for step in rest.steps] == [
        (2, "answer")
    ]
    assert rest.total_tokens is None


@pytest.mark.parametrize("bad", [b"{broken\n", b'{"type":"CHECKPOINT"}\n'])
def test_bad_record_does_not_hold_a_never_switched_session(bad: bytes) -> None:
    """A bad line cannot make later work private when tracing never switched."""
    data = record("USER_INPUT", "question") + bad + record("PLANNER_RESPONSE", "answer")
    piece = project_antigravity_session(data)
    assert [step["message"] for step in piece.steps] == ["question", "answer"]


def test_undated_record_holds_when_history_has_a_switch() -> None:
    """A missing time remains private when a switch may overlap the record."""
    data = b'{"type":"CHECKPOINT"}\n' + record(
        "PLANNER_RESPONSE", "answer", created_at="1970-01-01T00:03:30Z"
    )
    piece = project_antigravity_session(data, periods=TracingPeriods((100.0, 200.0)))
    assert piece.steps == []


def expected_sequence(sequence: tuple[str, ...]) -> list[str] | None:
    """Independently apply the stated on/off, idle and command rules."""
    on, opened, held, command = True, False, False, False
    output: list[str] = []
    for index, event in enumerate(sequence):
        if event == "off":
            if not on:
                return None
            on = False
            held |= opened
        elif event == "on":
            if on:
                return None
            on = True
            held |= opened
        elif event == "idle":
            if command:
                return None
            opened, held = False, False
        else:
            if event == "start":
                if command:
                    return None
                command = True
            elif event == "result":
                if not command:
                    return None
                command = False
            if on and not held:
                output.append(f"{event}-{index}")
            opened = True
    return output


def replay_sequence(
    sequence: tuple[str, ...], cuts: int, *, switch_inside_next: bool = False
) -> list[str]:
    """Replay the same records with persisted state at each selected wake."""
    switches: list[float] = []
    stops: list[dict[str, int]] = []
    pending = b""
    absolute = 0
    privacy: dict[str, Any] | None = None
    output: list[str] = []
    next_step = 1
    for index, event in enumerate(sequence):
        instant = float(index + 1)
        if event in ("on", "off"):
            if (
                switch_inside_next
                and index + 1 < len(sequence)
                and sequence[index + 1] in ("prompt", "start", "result", "answer")
            ):
                instant += 1.25
            switches.append(instant)
        elif event == "idle":
            stops.append(
                {"generation": len(switches), "boundary": absolute + len(pending)}
            )
        else:
            kind = {
                "prompt": "USER_INPUT",
                "start": "PLANNER_RESPONSE",
                "result": "GENERIC",
                "answer": "PLANNER_RESPONSE",
            }[event]
            entry = {
                "type": kind,
                "content": f"{event}-{index}",
                "created_at": datetime.fromtimestamp(instant, UTC).isoformat(),
                "source": "fixture",
                "status": "DONE",
                "step_index": index,
            }
            if event == "start":
                entry["tool_calls"] = [{"name": "command", "args": {}}]
            pending += (json.dumps(entry) + "\n").encode()
        if cuts & (1 << index) or index == len(sequence) - 1:
            piece = project_antigravity_session(
                pending,
                next_step_id=next_step,
                force=index == len(sequence) - 1,
                periods=TracingPeriods(tuple(switches)),
                privacy=privacy,
                idle_stops=stops,
                start_offset=absolute,
            )
            for step in piece.steps:
                output.append(step["message"])
                for res in (step.get("observation") or {}).get("results", []):
                    if not (res.get("extra") or {}).get(MISSING_RESULT_KEY):
                        output.append(res["content"])
            privacy, stops = piece.saved["privacy"], piece.saved["idle_stops"]
            absolute += piece.consumed
            pending = pending[piece.consumed :]
            next_step = piece.next_step_id
    return output


def test_all_short_event_sequences_agree_across_wake_boundaries() -> None:
    """Replay all valid sequences through length four with every wake cut."""
    choices = ("prompt", "start", "result", "answer", "idle", "off", "on")
    for length in range(1, 5):
        for sequence in product(choices, repeat=length):
            want = expected_sequence(sequence)
            if want is None:
                continue
            for cuts in range(1 << (length - 1)):
                assert replay_sequence(sequence, cuts) == want, (sequence, cuts)


@pytest.mark.parametrize("first", ["prompt", "start", "answer", "idle", "off"])
def test_five_event_reader_sequences_by_first_event(first: str) -> None:
    """Replay all valid length-five sequences with each possible wake cut."""
    choices = ("prompt", "start", "result", "answer", "idle", "off", "on")
    for suffix in product(choices, repeat=4):
        sequence = (first, *suffix)
        want = expected_sequence(sequence)
        if want is not None:
            for cuts in range(16):
                assert replay_sequence(sequence, cuts) == want, (sequence, cuts)


@pytest.mark.parametrize("first", ["prompt", "start", "answer", "idle", "off"])
def test_rule_all_valid_sequences_through_seven(first: str) -> None:
    """Check the bare transition rule on every possible valid short history."""
    from ge_cli_core import antigravity_session

    advance = getattr(antigravity_session, "advance_privacy", None)
    assert callable(advance)
    checked = 0

    def walk(
        sequence: tuple[str, ...],
        state: dict[str, Any],
        on: bool,
        opened: bool,
        held: bool,
        command: bool,
        tainted: bool,
        position: int,
    ) -> None:
        """Build only feasible next events and copy saved state at every cut."""
        nonlocal checked
        checked += 1
        if len(sequence) == 7:
            return
        choices = ["prompt", "answer", "off" if on else "on"]
        choices += ["result"] if command else ["start", "idle"]
        if not sequence:
            choices = [first]
        for event in choices:
            current = dict(state)
            now_on, now_open, now_held, now_command, now_tainted = (
                on,
                opened,
                held,
                command,
                tainted,
            )
            next_position = position
            if event in ("off", "on"):
                advance(current, "switch", position)
                now_on = not on
                now_held = held or opened
                now_tainted = tainted or command
            elif event == "idle":
                advance(current, "idle", position)
                now_open, now_held = False, False
            else:
                visible = advance(current, "record", position)
                assert visible == (on and not held), (*sequence, event)
                if event == "start":
                    now_command, now_tainted = True, not on
                elif event == "result":
                    if tainted:
                        assert not visible, (*sequence, event)
                    now_command, now_tainted = False, False
                now_open = True
                next_position += 1
            assert current["held"] == now_held, (*sequence, event)
            assert (current["switches"] % 2 == 0) == now_on, (*sequence, event)
            assert (next_position > current["idle_boundary"]) == now_open, (
                *sequence,
                event,
            )
            walk(
                (*sequence, event),
                current,
                now_on,
                now_open,
                now_held,
                now_command,
                now_tainted,
                next_position,
            )

    walk(
        (),
        {"idle_boundary": 0, "held": False, "switches": 0},
        True,
        False,
        False,
        False,
        False,
        0,
    )
    assert checked > 1


def test_second_precision_record_overlapping_off_switch_is_not_sent() -> None:
    """An off-period record stamped to the switch's second stays private."""
    private = record("USER_INPUT", "made-up private", created_at="1970-01-01T00:01:40Z")
    public = record("USER_INPUT", "made-up public", created_at="1970-01-01T00:01:45Z")
    piece = project_antigravity_session(
        private + public,
        periods=TracingPeriods((100.285, 104.705)),
        idle_stops=[{"generation": 1, "boundary": len(private)}],
    )
    assert [step["message"] for step in piece.steps] == ["made-up public"]


@pytest.mark.parametrize(
    ("switches", "visible"),
    [
        ((99.999,), False),
        ((100.500,), False),
        ((101.000,), True),
        ((90.000, 99.999), True),
        ((90.000, 100.500), False),
        ((90.000, 101.000), False),
    ],
)
def test_whole_second_switch_boundaries(
    switches: tuple[float, ...], visible: bool
) -> None:
    """A whole-second record is visible only when its entire second is on."""
    data = record("USER_INPUT", "made-up", created_at="1970-01-01T00:01:40Z")
    piece = project_antigravity_session(data, periods=TracingPeriods(switches))
    assert bool(piece.steps) is visible


def test_fractional_record_uses_its_instant() -> None:
    """A fractional timestamp before the switch does not overlap the switch."""
    data = record("USER_INPUT", "made-up", created_at="1970-01-01T00:01:40.250Z")
    piece = project_antigravity_session(data, periods=TracingPeriods((100.500,)))
    assert [step["message"] for step in piece.steps] == ["made-up"]


def test_ambiguous_second_wake_cuts_only_differ_for_already_sent_steps() -> None:
    """Never send off records; a cut differs only for an earlier wake before a switch
    in that record's own second."""
    on_record = record("USER_INPUT", "made-up on", created_at="1970-01-01T00:01:40Z")
    early = project_antigravity_session(on_record)
    late = project_antigravity_session(on_record, periods=TracingPeriods((100.285,)))
    assert [step["message"] for step in early.steps] == ["made-up on"]
    assert late.steps == []

    private_record = record(
        "USER_INPUT", "made-up private", created_at="1970-01-01T00:01:40Z"
    )
    for switches in ((100.285,), (100.285, 104.705)):
        piece = project_antigravity_session(
            private_record, periods=TracingPeriods(switches)
        )
        assert piece.steps == []


def test_fractional_record_exactly_on_switch_is_private() -> None:
    """A fractional timestamp tied with a switch is treated as private."""
    data = record("USER_INPUT", "made-up", created_at="1970-01-01T00:01:40.500Z")
    piece = project_antigravity_session(data, periods=TracingPeriods((100.500,)))
    assert piece.steps == []


@pytest.mark.parametrize("first", ["prompt", "start", "answer", "idle", "off"])
def test_sequence_switches_inside_following_record_second(first: str) -> None:
    """Off records never send, and wake cuts agree once the switch is observed."""
    choices = ("prompt", "start", "result", "answer", "idle", "off", "on")
    for suffix in product(choices, repeat=3):
        sequence = (first, *suffix)
        if expected_sequence(sequence) is None:
            continue
        whole = replay_sequence(sequence, 0, switch_inside_next=True)
        for cuts in range(8):
            actual = replay_sequence(sequence, cuts, switch_inside_next=True)
            assert actual == whole, (sequence, cuts)
            on = True
            for index, event in enumerate(sequence):
                if event == "off":
                    on = False
                elif event == "on":
                    on = True
                elif event != "idle" and not on:
                    assert f"{event}-{index}" not in actual, (sequence, cuts)


def test_cached_input_is_included_in_prompt_and_session_totals() -> None:
    """Cache reads add to the fresh input count in the captured log shape."""
    log = record(
        "PLANNER_RESPONSE",
        "answer",
        model="claude-sonnet-5-6",
        input_tokens=2152,
        output_tokens=29,
        cache_read_tokens=14314,
    )
    piece = project_antigravity_session(log)
    assert piece.steps[0]["metrics"] == {
        "prompt_tokens": 16466,
        "completion_tokens": 29,
        "cached_tokens": 14314,
        "extra": {},
    }
    assert piece.total_tokens == 16495


def test_made_up_model_change_uses_each_reply_model() -> None:
    """A made-up session uses each reply's model after a model change."""
    log = record(
        "PLANNER_RESPONSE",
        "first",
        model="first-model",
        input_tokens=12,
        output_tokens=7,
        cache_read_tokens=3,
    ) + record(
        "PLANNER_RESPONSE",
        "second",
        model="second-model",
        input_tokens=16,
        output_tokens=8,
        cache_read_tokens=4,
    )
    piece = project_antigravity_session(log)
    assert [step["model_name"] for step in piece.steps] == [
        "first-model",
        "second-model",
    ]
    assert [step["metrics"]["prompt_tokens"] for step in piece.steps] == [15, 20]
    assert piece.total_tokens == 50


def test_delayed_stop_behind_read_record_cannot_clear_hold_or_advance_boundary() -> (
    None
):
    """A delayed Stop behind a read record keeps work held and stays unrecorded."""
    first = record("USER_INPUT", "first", created_at="1970-01-01T00:01:30Z")
    second = record(
        "GENERIC", "running", created_at="1970-01-01T00:01:32Z", status="RUNNING"
    )
    after_switch = record(
        "SYSTEM_MESSAGE", "private result", created_at="1970-01-01T00:03:30Z"
    )
    piece1 = project_antigravity_session(first + second)
    assert [step["message"] for step in piece1.steps] == ["first", "running"]
    piece2 = project_antigravity_session(
        b"",
        privacy=piece1.saved["privacy"],
        idle_stops=[{"boundary": len(first), "generation": 0}],
        idle_history=piece1.saved["idle_history"],
        start_offset=piece1.consumed,
    )
    assert piece2.saved["privacy"]["idle_boundary"] < piece1.consumed
    assert piece2.saved["idle_history"] == []
    piece3 = project_antigravity_session(
        after_switch,
        periods=TracingPeriods((100.0, 200.0)),
        privacy=piece2.saved["privacy"],
        idle_stops=piece2.saved["idle_stops"],
        idle_history=piece2.saved["idle_history"],
        start_offset=piece1.consumed,
    )
    assert piece3.steps == []
    assert piece3.held is True


def test_replay_from_zero_after_two_off_on_cycles_matches_first_pass() -> None:
    """Rewinding to 0 keeps effective stops, drops late ones and replays identically."""
    from ge_cli_core.antigravity_session import reset_antigravity_saved

    r1 = record("USER_INPUT", "prompt 1", created_at="1970-01-01T00:00:50Z")
    p1 = record("GENERIC", "private 1", created_at="1970-01-01T00:02:30Z")
    p1_res = record(
        "SYSTEM_MESSAGE", "private res 1", created_at="1970-01-01T00:03:30Z"
    )
    dropped = record("USER_INPUT", "dropped held", created_at="1970-01-01T00:03:35Z")
    r2 = record(
        "PLANNER_RESPONSE",
        "prompt 2",
        created_at="1970-01-01T00:03:40Z",
        input_tokens=10,
        output_tokens=5,
    )
    p2 = record("GENERIC", "private 2", created_at="1970-01-01T00:05:50Z")
    p2_res = record(
        "SYSTEM_MESSAGE", "private res 2", created_at="1970-01-01T00:06:50Z"
    )
    r3 = record(
        "PLANNER_RESPONSE",
        "prompt 3",
        created_at="1970-01-01T00:07:00Z",
        input_tokens=20,
        output_tokens=7,
    )

    offset = 0
    next_id = 1
    saved: dict[str, Any] = {}
    pass1_steps: list[tuple[int, str]] = []
    pass1_tokens = 0

    def feed(
        chunk: bytes,
        switches: tuple[float, ...],
        extra_stops: list[dict[str, int]] | None = None,
    ) -> None:
        """Project one incremental chunk with any newly delivered idle markers."""
        nonlocal offset, next_id, saved, pass1_tokens
        stops = list(saved.get("idle_stops", [])) + list(extra_stops or [])
        piece = project_antigravity_session(
            chunk,
            next_step_id=next_id,
            periods=TracingPeriods(switches),
            privacy=saved.get("privacy"),
            idle_stops=stops,
            idle_history=saved.get("idle_history"),
            start_offset=offset,
        )
        pass1_steps.extend((s["step_id"], s["message"]) for s in piece.steps)
        pass1_tokens += piece.total_tokens or 0
        offset += piece.consumed
        next_id = piece.next_step_id
        saved = piece.saved

    feed(r1, (), [{"boundary": len(r1), "generation": 0}])
    held_boundary = len(r1) + len(p1) + len(p1_res)
    feed(p1 + p1_res + dropped, (100.0, 200.0))
    # Late Stop captured before `dropped` arrives after `dropped` was read and dropped.
    feed(b"", (100.0, 200.0), [{"boundary": held_boundary, "generation": 2}])
    feed(b"", (100.0, 200.0), [{"boundary": offset, "generation": 2}])
    feed(r2, (100.0, 200.0))
    feed(p2 + p2_res, (100.0, 200.0, 300.0, 400.0))
    feed(b"", (100.0, 200.0, 300.0, 400.0), [{"boundary": offset, "generation": 4}])
    feed(r3, (100.0, 200.0, 300.0, 400.0))
    assert pass1_steps == [(1, "prompt 1"), (2, "prompt 2"), (3, "prompt 3")]
    assert pass1_tokens == 42

    rewound = reset_antigravity_saved(saved, keep_stops=True)
    assert "privacy" not in rewound
    assert all(s["boundary"] != held_boundary for s in rewound["idle_stops"])
    full = r1 + p1 + p1_res + dropped + r2 + p2 + p2_res + r3
    replay = project_antigravity_session(
        full,
        next_step_id=1,
        periods=TracingPeriods((100.0, 200.0, 300.0, 400.0)),
        privacy=rewound.get("privacy"),
        idle_stops=rewound.get("idle_stops"),
        idle_history=rewound.get("idle_history"),
        start_offset=0,
    )
    assert [(s["step_id"], s["message"]) for s in replay.steps] == pass1_steps
    assert replay.total_tokens == pass1_tokens
    assert reset_antigravity_saved(saved, keep_stops=False) == {}


def test_a_canceled_record_is_marked_aborted() -> None:
    """A cut reply and a cancelled tool carry the mark; no other record does."""
    log = b"".join(
        [
            record("USER_INPUT", "question"),
            record("PLANNER_RESPONSE", "cut", status="CANCELED"),
            record("GENERIC", "Step was canceled", status="CANCELED"),
            record("PLANNER_RESPONSE", "whole"),
        ]
    )
    steps = project_antigravity_session(log).steps
    assert [step.get("extra") for step in steps] == [
        None,
        {"stop_reason": "aborted"},
        {"status": "CANCELED", "stop_reason": "aborted"},
        None,
    ]


def test_parallel_and_failing_calls_attach_results_by_step_index() -> None:
    """Real-shape parallel and failing GENERIC results attach by step_index."""
    user = record("USER_INPUT", "SCENARIO_ONE", source="USER_EXPLICIT", step_index=0)
    parallel_call = record(
        "PLANNER_RESPONSE",
        "",
        source="MODEL",
        step_index=1,
        model="gemini-api://gemini-helium-high",
        input_tokens=100,
        cache_read_tokens=0,
        output_tokens=20,
        tool_calls=[
            {"name": "run_command", "args": {"CommandLine": "sleep 2 && echo SLOW"}},
            {"name": "run_command", "args": {"CommandLine": "echo FAST"}},
        ],
    )
    slow_res = record(
        "GENERIC",
        "Created At: 2026-12-23T14:39:42Z\nCompleted At: 2026-12-23T14:39:44Z\n"
        "Command exited with code 0.\n\nCommand output:\nSLOW\r\n",
        source="MODEL",
        step_index=2,
        exit_code=0,
    )
    fast_res = record(
        "GENERIC",
        "Created At: 2026-12-23T14:39:42Z\nCompleted At: 2026-12-23T14:39:42Z\n"
        "Command exited with code 0.\n\nCommand output:\nFAST\r\n",
        source="MODEL",
        step_index=3,
        exit_code=0,
    )
    fail_call = record(
        "PLANNER_RESPONSE",
        "",
        source="MODEL",
        step_index=4,
        model="gemini-api://gemini-helium-high",
        input_tokens=100,
        cache_read_tokens=0,
        output_tokens=20,
        tool_calls=[
            {"name": "read_file", "args": {"Path": "/missing.txt"}},
            {"name": "run_command", "args": {"CommandLine": "exit 2"}},
        ],
    )
    err_res = record(
        "GENERIC",
        "Encountered error in step execution: file does not exist",
        source="MODEL",
        step_index=5,
        status="ERROR",
        error="file does not exist",
    )
    exit2_res = record(
        "GENERIC",
        "Command exited with code 2.\n\nCommand output:\nBAD_STDERR\r\n",
        source="MODEL",
        step_index=6,
        status="DONE",
        exit_code=2,
    )

    # PostToolUse read sees PLANNER_RESPONSE before its GENERIC results exist.
    held = project_antigravity_session(user + parallel_call)
    assert [step["source"] for step in held.steps] == ["user"]
    assert held.consumed == len(user)

    # PostInvocation read receives PLANNER_RESPONSE plus all GENERIC results.
    rest = project_antigravity_session(
        parallel_call + slow_res + fast_res + fail_call + err_res + exit2_res,
        next_step_id=held.next_step_id,
        privacy=held.saved["privacy"],
        idle_stops=held.saved["idle_stops"],
        idle_history=held.saved["idle_history"],
        start_offset=held.consumed,
    )
    assert [step["source"] for step in rest.steps] == ["agent", "agent"]
    assert rest.steps[0]["observation"]["results"] == [
        {
            "source_call_id": "1-0",
            "content": "Created At: 2026-12-23T14:39:42Z\n"
            "Completed At: 2026-12-23T14:39:44Z\n"
            "Command exited with code 0.\n\nCommand output:\nSLOW\r\n",
            "extra": {"status": "DONE", "exit_code": 0},
        },
        {
            "source_call_id": "1-1",
            "content": "Created At: 2026-12-23T14:39:42Z\n"
            "Completed At: 2026-12-23T14:39:42Z\n"
            "Command exited with code 0.\n\nCommand output:\nFAST\r\n",
            "extra": {"status": "DONE", "exit_code": 0},
        },
    ]
    fail_results = rest.steps[1]["observation"]["results"]
    assert fail_results[0]["source_call_id"] == "4-0"
    assert fail_results[0]["content"].endswith("\n\n[error] tool reported failure")
    assert fail_results[0]["extra"] == {
        "status": "ERROR",
        "error": "file does not exist",
        "tool_result_is_error": True,
    }
    assert fail_results[1]["source_call_id"] == "4-1"
    assert fail_results[1]["content"].endswith("\n\n[error] tool reported failure")
    assert fail_results[1]["extra"] == {
        "status": "DONE",
        "exit_code": 2,
        "tool_result_is_error": True,
    }
    assert rest.total_tokens == 240


def test_canceled_and_partial_parallel_cancel_attach_and_mark_aborted() -> None:
    """Real-shape single and partial-parallel CANCELED results attach and abort."""
    log = b"".join(
        [
            record(
                "PLANNER_RESPONSE",
                "",
                source="MODEL",
                step_index=8,
                tool_calls=[
                    {"name": "run_command", "args": {"CommandLine": "echo QUICK"}},
                    {"name": "run_command", "args": {"CommandLine": "sleep 30"}},
                ],
            ),
            record(
                "GENERIC",
                "Command exited with code 0.\n\nCommand output:\nQUICK\r\n",
                source="MODEL",
                step_index=9,
                status="DONE",
                exit_code=0,
            ),
            record(
                "GENERIC",
                "Step was canceled",
                source="MODEL",
                step_index=10,
                status="CANCELED",
            ),
            record(
                "USER_INPUT", "AFTER_PCANCEL", source="USER_EXPLICIT", step_index=11
            ),
            record("PLANNER_RESPONSE", "PCANCEL_DONE", source="MODEL", step_index=12),
        ]
    )
    piece = project_antigravity_session(log)
    assert [step["source"] for step in piece.steps] == ["agent", "user", "agent"]
    assert piece.steps[0]["extra"] == {"stop_reason": "aborted"}
    assert piece.steps[0]["observation"]["results"] == [
        {
            "source_call_id": "8-0",
            "content": "Command exited with code 0.\n\nCommand output:\nQUICK\r\n",
            "extra": {"status": "DONE", "exit_code": 0},
        },
        {
            "source_call_id": "8-1",
            "content": "Step was canceled",
            "extra": {"status": "CANCELED"},
        },
    ]


def test_unreturned_call_flushes_missing_on_next_turn_idle_stop_or_force() -> None:
    """A killed or unreturned call stays held until next record, exact idle or force."""
    user = record("USER_INPUT", "SCENARIO_KILL", source="USER_EXPLICIT", step_index=0)
    call = record(
        "PLANNER_RESPONSE",
        "",
        source="MODEL",
        step_index=1,
        tool_calls=[{"name": "run_command", "args": {"CommandLine": "sleep 30"}}],
    )
    data = user + call

    # Without final/force/idle at exact boundary, the call remains held.
    still_running = project_antigravity_session(
        data, idle_stops=[{"boundary": len(data) + 50, "generation": 0}]
    )
    assert [step["source"] for step in still_running.steps] == ["user"]
    assert still_running.consumed == len(user)

    # Exact-boundary idle Stop, force, or a following USER_INPUT closes with missing.
    for variant in (
        project_antigravity_session(
            data, idle_stops=[{"boundary": len(data), "generation": 0}]
        ),
        project_antigravity_session(data, force=True),
        project_antigravity_session(data, final=True, final_before=len(data)),
        project_antigravity_session(
            data, final=True, final_before=len(data), start_offset=5000
        ),
    ):
        assert [step["source"] for step in variant.steps] == ["user", "agent"]
        assert variant.steps[1]["observation"]["results"] == [
            {
                "source_call_id": "1-0",
                "content": "[no output recorded]",
                "extra": {MISSING_RESULT_KEY: True},
            }
        ]
        assert variant.consumed == len(data)

    follow_up = record("USER_INPUT", "next", source="USER_EXPLICIT", step_index=2)
    resumed = project_antigravity_session(data + follow_up)
    assert [step["source"] for step in resumed.steps] == ["user", "agent", "user"]
    assert resumed.steps[1]["observation"]["results"][0]["extra"] == {
        MISSING_RESULT_KEY: True
    }


def test_subagent_call_and_background_system_message_keep_turns_intact() -> None:
    """Background RUNNING result, trailing SYSTEM_MESSAGE and invoke_subagent pair."""
    log = b"".join(
        [
            record(
                "PLANNER_RESPONSE",
                "",
                source="MODEL",
                step_index=7,
                tool_calls=[
                    {"name": "run_command", "args": {"CommandLine": "sleep 2"}}
                ],
            ),
            record(
                "GENERIC",
                "Tool is running as a background task",
                source="MODEL",
                step_index=8,
                status="RUNNING",
            ),
            record(
                "PLANNER_RESPONSE",
                "",
                source="MODEL",
                step_index=9,
                tool_calls=[
                    {"name": "run_command", "args": {"CommandLine": "sleep 3"}}
                ],
            ),
            record(
                "GENERIC",
                "Command exited with code 0.\n\nCommand output:\nFG\r\n",
                source="MODEL",
                step_index=10,
                status="DONE",
                exit_code=0,
            ),
            record(
                "SYSTEM_MESSAGE",
                "background task finished",
                source="SYSTEM",
                step_index=11,
            ),
            record(
                "PLANNER_RESPONSE",
                "",
                source="MODEL",
                step_index=12,
                tool_calls=[{"name": "invoke_subagent", "args": {"Role": "Helper"}}],
            ),
            record(
                "GENERIC",
                'Created the following subagent:\n{"conversationId": "child"}',
                source="MODEL",
                step_index=13,
                status="DONE",
            ),
        ]
    )
    piece = project_antigravity_session(log)
    assert [step["source"] for step in piece.steps] == [
        "agent",
        "agent",
        "system",
        "agent",
    ]
    assert piece.steps[0]["observation"]["results"][0]["extra"] == {"status": "RUNNING"}
    assert piece.steps[1]["observation"]["results"][0]["source_call_id"] == "9-0"
    assert piece.steps[2]["message"] == "background task finished"
    assert "conversationId" in piece.steps[3]["observation"]["results"][0]["content"]


def test_intervening_system_message_and_duplicate_step_index_stay_separate() -> None:
    """Uncertain links close the call missing and keep unmatched GENERIC separate."""
    intervening = b"".join(
        [
            record(
                "PLANNER_RESPONSE",
                "calling",
                source="MODEL",
                step_index=1,
                tool_calls=[{"name": "read_file", "args": {"Path": "a"}}],
            ),
            record("SYSTEM_MESSAGE", "system note", source="SYSTEM", step_index=2),
            record("GENERIC", "late output", source="MODEL", step_index=3),
        ]
    )
    piece = project_antigravity_session(intervening)
    assert [step["source"] for step in piece.steps] == ["agent", "system", "system"]
    assert piece.steps[0]["observation"]["results"][0]["extra"] == {
        MISSING_RESULT_KEY: True
    }
    assert piece.steps[2]["message"] == "late output"

    duplicate = b"".join(
        [
            record(
                "PLANNER_RESPONSE",
                "two calls",
                source="MODEL",
                step_index=1,
                tool_calls=[
                    {"name": "read_file", "args": {"Path": "a"}},
                    {"name": "read_file", "args": {"Path": "b"}},
                ],
            ),
            record("GENERIC", "first", source="MODEL", step_index=2),
            record("GENERIC", "dup", source="MODEL", step_index=2),
        ]
    )
    dup_piece = project_antigravity_session(duplicate)
    assert [step["source"] for step in dup_piece.steps] == ["agent", "system"]
    assert dup_piece.steps[0]["observation"]["results"][0]["content"] == "first"
    assert dup_piece.steps[0]["observation"]["results"][1]["extra"] == {
        MISSING_RESULT_KEY: True
    }
    assert dup_piece.steps[1]["message"] == "dup"


def test_private_result_never_attaches_to_visible_call() -> None:
    """An off-period GENERIC is dropped and never attaches to a visible call."""
    call = record(
        "PLANNER_RESPONSE",
        "visible call",
        source="MODEL",
        step_index=1,
        created_at="1970-01-01T00:01:30Z",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo secret"}}],
    )
    private_res = record(
        "GENERIC",
        "SECRET_RESULT",
        source="MODEL",
        step_index=2,
        created_at="1970-01-01T00:02:30Z",
    )
    piece = project_antigravity_session(
        call + private_res, periods=TracingPeriods((100.0,))
    )
    assert len(piece.steps) == 1
    assert piece.steps[0]["message"] == "visible call"
    assert piece.steps[0]["observation"]["results"] == [
        {
            "source_call_id": "1-0",
            "content": "[no output recorded]",
            "extra": {MISSING_RESULT_KEY: True},
        }
    ]
    assert "SECRET_RESULT" not in json.dumps(piece.steps)
    assert piece.held is True
