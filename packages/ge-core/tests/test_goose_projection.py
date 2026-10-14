from __future__ import annotations

import json
from pathlib import Path

from ge_core.codex_projection import ProjectionState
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


def test_a_long_turn_is_written_out_in_steps_with_nothing_cut(monkeypatch) -> None:
    """Deltas past the flush size become consecutive steps whose text joins whole."""
    from ge_core import goose_projection

    monkeypatch.setattr(goose_projection, "PENDING_FLUSH_CHARS", 10)
    projector = IncrementalGooseProjector()
    deltas = [f"part{index:02d}-" for index in range(9)]
    steps = []
    for delta in deltas:
        line = _message("m1", "assistant", [{"type": "text", "text": delta}])
        steps.extend(projector.feed_line(line))
    assert len(steps) == 4
    assert projector.pending_chars < 10
    final = projector.feed([], finalize=True).steps
    messages = [step["message"] for step in steps + final]
    assert "".join(messages) == "".join(deltas)
    assert [step["step_id"] for step in steps + final] == [1, 2, 3, 4, 5]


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


def _request(call_id: str, args: dict) -> dict:
    return {
        "type": "toolRequest",
        "id": call_id,
        "toolCall": {"status": "success", "value": {"name": "read", "arguments": args}},
    }


def test_out_of_range_created_timestamp_is_ignored() -> None:
    projector = IncrementalGooseProjector()
    projector.feed_line(
        _message("id-1", "assistant", [{"type": "text", "text": "hi"}], created=10**18)
    )
    step = projector.feed([], finalize=True).steps[0]
    assert step["timestamp"] is None
    assert step["message"] == "hi"


def test_goose_carries_huge_results_banners_and_many_calls_whole() -> None:
    """A 3 MiB tool result, banner line and 500 calls in one turn lose nothing."""
    big = "x" * (3 * 1024 * 1024)
    projector = IncrementalGooseProjector()
    banner = projector.feed_line(big)
    assert banner[0]["message"] == big
    requests = [
        {
            "type": "toolRequest",
            "id": f"call-{i}",
            "toolCall": {
                "status": "success",
                "value": {"name": "read", "arguments": {"path": "p" * 4096}},
            },
        }
        for i in range(500)
    ]
    projector.feed_line(_message("id-1", "assistant", requests))
    response = {
        "type": "toolResponse",
        "id": "call-0",
        "toolResult": {
            "status": "success",
            "value": {"content": [{"type": "text", "text": big}], "isError": False},
        },
    }
    projector.feed_line(_message("id-2", "user", [response]))
    steps = projector.feed([], finalize=True).steps
    results = steps[0]["observation"]["results"]
    assert len(results) == 500 and results[0]["content"] == big
