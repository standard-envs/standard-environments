from __future__ import annotations

import json
from pathlib import Path

import pytest

from ge_core.codex_projection import ProjectionState, TailLimitError
from ge_core.goose_projection import (
    GooseProjector,
    IncrementalGooseProjector,
)

FIXTURE = Path(__file__).parent / "fixtures" / "goose-1.49-stream.jsonl"


def _fixture_lines() -> list[str]:
    return FIXTURE.read_text().splitlines()


def _message(msg_id: str, role: str, content: list[dict], *, created: int = 1) -> str:
    return json.dumps(
        {
            "type": "message",
            "message": {
                "id": msg_id,
                "role": role,
                "created": created,
                "content": content,
            },
        },
        separators=(",", ":"),
    )


def test_goose_projector_matches_real_1_49_fixture() -> None:
    projection = GooseProjector().project(_fixture_lines())
    assert projection.state is ProjectionState.SUPPORTED
    assert projection.agent["name"] == "goose"
    assert (
        projection.agent["model_name"]
        == "openrouter/inclusionai/ling-3.0-flash-fin:free"
    )

    steps = projection.steps
    # 5 banner lines + 1 turn with 3 parallel tool calls + 1 final turn.
    assert len(steps) == 7
    assert [step["source"] for step in steps] == [
        "system",
        "system",
        "system",
        "system",
        "system",
        "agent",
        "agent",
    ]

    turn = steps[5]
    assert "understanding the task" in turn["message"]
    assert "I'll start by exploring the workspace" in turn["message"]
    assert [call["function_name"] for call in turn["tool_calls"]] == [
        "filesystem_server__list_files",
        "filesystem_server__search_files",
        "filesystem_server__search_files",
    ]
    results = {
        r["source_call_id"]: r["content"] for r in turn["observation"]["results"]
    }
    assert results["call_ebb6f816fe3c4bb1a3a65746"] == "[not found: /workspace]\n"
    assert results["call_165b11f785a847db82ca3254"].startswith("No files matching")
    assert results["call_f6284d1f9a3e4e9c95d50492"].startswith("[tool error] ")
    assert "permission denied" in results["call_f6284d1f9a3e4e9c95d50492"]

    final = steps[6]
    assert final["source"] == "agent"
    assert "Task complete" in final["message"]
    assert "tool_calls" not in final


def test_banner_lines_stay_visible_and_do_not_start_a_turn() -> None:
    projector = IncrementalGooseProjector()
    steps: list[dict] = []
    steps.extend(projector.feed_line("goose is ready"))
    assert len(steps) == 1
    assert steps[0] == {
        "step_id": 1,
        "timestamp": None,
        "source": "system",
        "message": "goose is ready",
    }
    assert projector.has_pending is False


def test_consecutive_thinking_and_text_deltas_fold_into_one_message() -> None:
    projector = IncrementalGooseProjector()
    steps: list[dict] = []
    steps.extend(
        projector.feed_line(
            _message("id-1", "assistant", [{"type": "thinking", "thinking": "Hmm"}])
        )
    )
    steps.extend(
        projector.feed_line(
            _message(
                "id-1",
                "assistant",
                [{"type": "thinking", "thinking": ", let me think."}],
            )
        )
    )
    steps.extend(
        projector.feed_line(
            _message("id-1", "assistant", [{"type": "text", "text": "Done."}])
        )
    )
    assert steps == []
    assert projector.has_pending is True
    flushed = projector.feed([], finalize=True).steps
    assert len(flushed) == 1
    assert flushed[0]["message"] == "Hmm, let me think.\n\nDone."


def test_a_new_message_id_flushes_the_previous_turn() -> None:
    projector = IncrementalGooseProjector()
    steps: list[dict] = []
    steps.extend(
        projector.feed_line(
            _message("id-1", "assistant", [{"type": "text", "text": "First."}])
        )
    )
    steps.extend(
        projector.feed_line(
            _message("id-2", "assistant", [{"type": "text", "text": "Second."}])
        )
    )
    assert len(steps) == 1
    assert steps[0]["message"] == "First."
    remaining = projector.feed([], finalize=True).steps
    assert len(remaining) == 1
    assert remaining[0]["message"] == "Second."


def test_error_tool_result_is_marked_in_observation() -> None:
    projector = IncrementalGooseProjector()
    request = _message(
        "id-1",
        "assistant",
        [
            {
                "type": "toolRequest",
                "id": "call-1",
                "toolCall": {
                    "status": "success",
                    "value": {"name": "read", "arguments": {}},
                },
            }
        ],
    )
    response = _message(
        "id-2",
        "user",
        [
            {
                "type": "toolResponse",
                "id": "call-1",
                "toolResult": {
                    "status": "error",
                    "value": {
                        "content": [{"type": "text", "text": "not found"}],
                        "isError": True,
                    },
                },
            }
        ],
    )
    projector.feed_line(request)
    projector.feed_line(response)
    steps = projector.feed([], finalize=True).steps
    assert steps[0]["observation"]["results"][0]["content"] == "[tool error] not found"


def test_oversized_tool_response_line_is_omitted_not_dropped() -> None:
    projector = IncrementalGooseProjector(native_line_limit=300)
    projector.feed_line(
        _message(
            "id-1",
            "assistant",
            [
                {
                    "type": "toolRequest",
                    "id": "call-1",
                    "toolCall": {
                        "status": "success",
                        "value": {"name": "search", "arguments": {}},
                    },
                }
            ],
        )
    )
    huge_response = _message(
        "id-2",
        "user",
        [
            {
                "type": "toolResponse",
                "id": "call-1",
                "toolResult": {
                    "status": "success",
                    "value": {
                        "content": [{"type": "text", "text": "x" * 5_000}],
                        "isError": False,
                    },
                },
            }
        ],
    )
    assert len(huge_response.encode()) > 300
    steps = projector.feed_line(huge_response)
    assert steps == []
    flushed = projector.feed([], finalize=True).steps
    content = flushed[0]["observation"]["results"][0]["content"]
    assert content.startswith("[Tool result omitted from live preview:")


def test_an_oversized_non_json_line_becomes_a_bounded_system_step() -> None:
    from ge_core.goose_projection import MAX_SYSTEM_MESSAGE_CHARS

    projector = IncrementalGooseProjector(native_line_limit=8)
    steps = projector.feed_line("not json but long enough to exceed the limit")
    assert steps[0]["source"] == "system"
    assert len(steps[0]["message"]) <= MAX_SYSTEM_MESSAGE_CHARS + 200


def test_an_oversized_json_line_that_is_not_a_tool_response_raises() -> None:
    projector = IncrementalGooseProjector(native_line_limit=64)
    with pytest.raises(TailLimitError):
        projector.feed_line(
            _message("id-1", "assistant", [{"type": "text", "text": "t" * 500}])
        )


def test_next_step_id_resumes_from_a_restored_cursor() -> None:
    projector = IncrementalGooseProjector(next_step_id=42)
    projector.feed_line(_message("id-1", "assistant", [{"type": "text", "text": "hi"}]))
    steps = projector.feed([], finalize=True).steps
    assert steps[0]["step_id"] == 42


def _tool_response(msg_id: str, call_id: str, text: str) -> str:
    return _message(
        msg_id,
        "user",
        [
            {
                "type": "toolResponse",
                "id": call_id,
                "toolResult": {
                    "status": "success",
                    "value": {
                        "content": [{"type": "text", "text": text}],
                        "isError": False,
                    },
                },
            }
        ],
    )


def test_cumulative_tool_results_in_one_turn_are_bounded(monkeypatch) -> None:
    """Many under-limit tool results must not add up past the pending budget
    (PR 243, Codex P1): the overflow is replaced by the omission note."""
    import ge_core.goose_projection as module

    # Each retained call is charged with its fallback (~130 bytes), so 1,300
    # fits three calls and two 400-byte results but not the third (PR 243).
    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", 1_300)
    projector = IncrementalGooseProjector(native_line_limit=10_000)
    projector.feed_line(_message("id-1", "assistant", _requests(3)))
    for i in range(3):
        projector.feed_line(_tool_response(f"resp-{i}", f"call-{i}", "y" * 400))
    step = projector.feed([], finalize=True).steps[0]
    contents = [r["content"] for r in step["observation"]["results"]]
    assert contents[0] == "y" * 400
    assert contents[1] == "y" * 400
    assert contents[2].startswith("[Tool result omitted from live preview: 400 bytes")


def _requests(count: int) -> list[dict]:
    return [
        {
            "type": "toolRequest",
            "id": f"call-{i}",
            "toolCall": {
                "status": "success",
                "value": {"name": "read", "arguments": {}},
            },
        }
        for i in range(count)
    ]


def test_retained_tool_calls_are_charged_against_the_turn_budget(monkeypatch) -> None:
    """Many tiny calls with no results must not add up past the pending budget
    (PR 243, Codex): the call and its fallback observation are charged up front."""
    import ge_core.goose_projection as module

    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", 300)
    projector = IncrementalGooseProjector(native_line_limit=10_000)
    projector.feed_line(_message("id-1", "assistant", _requests(10)))
    step = projector.feed([], finalize=True).steps[0]
    assert 0 < len(step["tool_calls"]) < 10
    assert len(step["observation"]["results"]) == len(step["tool_calls"])


def test_a_tool_response_for_no_pending_call_is_never_retained(monkeypatch) -> None:
    """Responses are matched to pending calls (PR 243, Codex): a stray one neither
    appears in the observation nor spends the turn's budget."""
    import ge_core.goose_projection as module

    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", 1_000)
    projector = IncrementalGooseProjector(native_line_limit=10_000)
    projector.feed_line(_message("id-1", "assistant", _requests(1)))
    projector.feed_line(_tool_response("resp-x", "call-nope", "z" * 700))
    projector.feed_line(_tool_response("resp-0", "call-0", "y" * 400))
    step = projector.feed([], finalize=True).steps[0]
    results = step["observation"]["results"]
    assert [r["source_call_id"] for r in results] == ["call-0"]
    assert results[0]["content"] == "y" * 400


def test_system_output_has_a_cumulative_budget(monkeypatch) -> None:
    """Non-JSON banner lines are bounded in aggregate, not only per line (PR 243,
    Codex): past the budget one omission note is emitted and the rest dropped."""
    import ge_core.goose_projection as module

    monkeypatch.setattr(module, "MAX_SYSTEM_TOTAL_BYTES", 100)
    projector = IncrementalGooseProjector(native_line_limit=10_000)
    steps = projector.feed(
        [f"banner line {i} " + "b" * 25 for i in range(6)], finalize=True
    ).steps
    assert [s["source"] for s in steps] == ["system"] * 3
    assert steps[0]["message"].startswith("banner line 0")
    assert steps[1]["message"].startswith("banner line 1")
    assert steps[2]["message"].startswith("[Further non-JSON output omitted")


def test_oversize_tool_arguments_drop_the_call_not_the_turn(monkeypatch) -> None:
    import ge_core.goose_projection as module

    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", 200)
    monkeypatch.setattr(module, "MAX_PENDING_TOOL_BYTES", 100)
    projector = IncrementalGooseProjector(native_line_limit=10_000)
    projector.feed_line(
        _message(
            "id-1",
            "assistant",
            [
                {"type": "text", "text": "about to write"},
                {
                    "type": "toolRequest",
                    "id": "call-1",
                    "toolCall": {
                        "status": "success",
                        "value": {"name": "write", "arguments": {"body": "z" * 500}},
                    },
                },
            ],
        )
    )
    step = projector.feed([], finalize=True).steps[0]
    assert step["message"] == "about to write"
    assert "tool_calls" not in step


def _request(call_id: str, args: dict) -> dict:
    return {
        "type": "toolRequest",
        "id": call_id,
        "toolCall": {"status": "success", "value": {"name": "read", "arguments": args}},
    }


def test_tool_requests_past_the_budget_are_dropped_not_appended(monkeypatch) -> None:
    import ge_core.goose_projection as module

    # One serialized call (~215 bytes) plus its fallback fits 300; two do not.
    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", 600)
    monkeypatch.setattr(module, "MAX_PENDING_TOOL_BYTES", 300)
    projector = IncrementalGooseProjector(native_line_limit=100_000)
    requests = [_request(f"call-{i}", {"body": "q" * 150}) for i in range(20)]
    projector.feed_line(_message("id-1", "assistant", requests))
    step = projector.feed([], finalize=True).steps[0]
    assert len(step["tool_calls"]) == 1


def test_tool_data_and_narration_share_one_turn_budget(monkeypatch) -> None:
    import ge_core.goose_projection as module

    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", 400)
    monkeypatch.setattr(module, "MAX_PENDING_TOOL_BYTES", 200)
    projector = IncrementalGooseProjector(native_line_limit=100_000)
    projector.feed_line(_message("id-1", "assistant", [_request("call-1", {})]))
    projector.feed_line(_tool_response("r-1", "call-1", "t" * 150))
    projector.feed_line(
        _message("id-1", "assistant", [{"type": "text", "text": "n" * 200}])
    )
    # The call, its fallback, and the narration are all charged (the 150-byte
    # result exceeds the 200-byte tool share and is dropped with its note).
    assert projector.pending_bytes >= 300
    with pytest.raises(TailLimitError):
        projector.feed_line(
            _message("id-1", "assistant", [{"type": "text", "text": "n" * 100}])
        )


def test_oversized_response_for_an_unknown_call_is_ignored() -> None:
    projector = IncrementalGooseProjector(native_line_limit=300)
    projector.feed_line(_message("id-1", "assistant", [_request("call-1", {})]))
    stray = _tool_response("r-9", "no-such-call", "x" * 5_000)
    assert len(stray.encode()) > 300
    projector.feed_line(stray)
    assert projector.pending_tool_results == {}


def test_out_of_range_created_timestamp_is_ignored() -> None:
    projector = IncrementalGooseProjector()
    projector.feed_line(
        _message("id-1", "assistant", [{"type": "text", "text": "hi"}], created=10**18)
    )
    step = projector.feed([], finalize=True).steps[0]
    assert step["timestamp"] is None
    assert step["message"] == "hi"


def test_huge_non_json_line_becomes_a_bounded_system_step() -> None:
    from ge_core.goose_projection import MAX_SYSTEM_MESSAGE_CHARS

    projector = IncrementalGooseProjector(native_line_limit=10**7)
    steps = projector.feed_line("banner " * 20_000)
    assert steps[0]["source"] == "system"
    assert len(steps[0]["message"]) < MAX_SYSTEM_MESSAGE_CHARS + 200
    assert "Rest of line omitted" in steps[0]["message"]


def test_a_real_result_releases_the_fallback_reservation(monkeypatch) -> None:
    """The call's fallback observation is reserved up front; a real result that
    fits once the reservation is released must not be omitted (PR 243)."""
    import ge_core.goose_projection as module

    projector = IncrementalGooseProjector(native_line_limit=10_000)
    projector.feed_line(_message("id-1", "assistant", _requests(1)))
    reserved = projector.pending_tool_bytes
    monkeypatch.setattr(module, "MAX_PENDING_TOOL_BYTES", reserved + 10)
    monkeypatch.setattr(module, "MAX_PENDING_MESSAGE_BYTES", reserved + 10)
    # 30 bytes: fits only because the 22-byte fallback reservation is released.
    projector.feed_line(_tool_response("resp-0", "call-0", "y" * 30))
    step = projector.feed([], finalize=True).steps[0]
    assert step["observation"]["results"][0]["content"] == "y" * 30
