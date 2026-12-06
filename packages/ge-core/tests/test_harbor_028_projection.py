"""Source-derived OpenCode V2 and Kiro projection cases for Harbor 0.28."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ge_core.harness_shapes import HARNESS_SHAPES
from ge_core.universal_projection import shaped

FIXTURES = Path(__file__).parent / "fixtures"


def _lines(name: str) -> list[str]:
    """Read a source-derived stream fixture."""
    return (FIXTURES / name).read_text().splitlines()


def _tool_calls(steps: list[dict]) -> list[dict]:
    """Flatten the projected tool calls."""
    return [call for step in steps for call in step.get("tool_calls") or []]


def _results(steps: list[dict]) -> list[dict]:
    """Flatten the projected tool observations."""
    return [
        result
        for step in steps
        for result in (step.get("observation") or {}).get("results", [])
    ]


def test_opencode_v2_open_steps_without_finish_preserve_partial_turns() -> None:
    """V2's final/incomplete turn need not have step_finish or token usage."""
    projection = shaped(HARNESS_SHAPES["opencode-v2"], "opencode-v2")().feed(
        _lines("opencode-v2-stream.jsonl"), finalize=True
    )
    assert [s["message"] for s in projection.steps if s["message"]] == [
        "First turn",
        "Final text",
    ]
    assert [c["function_name"] for c in _tool_calls(projection.steps)] == ["shell"]
    assert [r["content"] for r in _results(projection.steps)] == ["fixture output"]
    assert projection.total_tokens == 15
    assert not projection.steps[-1].get("metrics")


def test_kiro_stream_pairs_call_updates_and_keeps_unknown_token_usage() -> None:
    """Kiro's ACP stream announces tool IDs later and credits are not tokens."""
    projection = shaped(HARNESS_SHAPES["kiro-cli"], "kiro-cli")().feed(
        _lines("kiro-cli-stream.jsonl"), finalize=True
    )
    calls = _tool_calls(projection.steps)
    assert [(c["tool_call_id"], c["function_name"]) for c in calls] == [
        ("call-1", "fs_write"),
        ("run_command_tooluse_2", "run_command"),
    ]
    assert [r["content"] for r in _results(projection.steps)] == ["written", "hello"]
    assert calls[0]["arguments"] == {"path": "hello.txt", "content": "hello"}
    assert any(s["message"] == "Done now." for s in projection.steps)
    assert projection.agent["model_name"] == "auto"
    assert projection.total_tokens is None
    assert projection.estimated_cost_usd is None
    assert all(not s.get("metrics") for s in projection.steps)


def test_v2_new_step_start_flushes_unfinished_previous_turn() -> None:
    """The next V2 step can start before a finish event was reported."""
    events = [
        {"type": "step_start"},
        {"type": "text", "part": {"text": "Before"}},
        {"type": "step_start"},
        {"type": "text", "part": {"text": "After"}},
    ]
    projection = shaped(HARNESS_SHAPES["opencode-v2"])().feed(
        [json.dumps(e) for e in events], finalize=True
    )
    assert [s["message"] for s in projection.steps] == ["Before", "After"]
    assert projection.total_tokens is None


def test_kiro_call_id_retains_tool_identity_without_interaction_metadata() -> None:
    """Kiro sometimes prefixes the ID itself with the actual tool name."""
    lines = [
        line
        for line in _lines("kiro-cli-stream.jsonl")
        if "pending_interaction" not in line
    ]
    projection = shaped(HARNESS_SHAPES["kiro-cli"])().feed(lines, finalize=True)
    assert _tool_calls(projection.steps)[1]["function_name"] == "run_command"


def test_kiro_final_metrics_report_credits_not_tokens(tmp_path: Path) -> None:
    """Harbor retains Kiro credits without guessing token counts or dollars."""
    with patch.dict(
        "os.environ",
        {"LITELLM_LOCAL_MODEL_COST_MAP": "true", "LITELLM_MODE": "PRODUCTION"},
        clear=True,
    ):
        from harbor.agents.installed.kiro_cli import KiroCli

        agent = KiroCli(logs_dir=tmp_path)
        trajectory = agent._convert_events_to_trajectory(
            [json.loads(line) for line in _lines("kiro-cli-stream.jsonl")]
        )
    assert trajectory is not None
    metrics = trajectory.final_metrics
    assert metrics is not None
    assert metrics.extra["kiro_credits"] == 0.2
    assert metrics.total_prompt_tokens is None
    assert metrics.total_completion_tokens is None
    assert metrics.total_cost_usd is None


def test_kiro_orphan_update_does_not_create_a_phantom_step() -> None:
    """An update without its matching tool_call is not a tool invocation."""
    line = json.dumps(
        {
            "type": "sessionUpdate",
            "data": {
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "absent",
                    "status": "completed",
                    "rawOutput": {"message": "orphan"},
                }
            },
        }
    )
    projection = shaped(HARNESS_SHAPES["kiro-cli"])().feed([line], finalize=True)
    assert projection.steps == []


def test_kiro_call_may_already_carry_its_final_result() -> None:
    """A tool_call can have a final status without a separate update."""
    event = {
        "type": "sessionUpdate",
        "data": {
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "run_command_tooluse_1",
                "title": "Run",
                "status": "completed",
                "rawOutput": {"output": "done"},
            }
        },
    }
    projection = shaped(HARNESS_SHAPES["kiro-cli"])().feed(
        [json.dumps(event)], finalize=True
    )
    assert [c["function_name"] for c in _tool_calls(projection.steps)] == [
        "run_command"
    ]
    assert [r["content"] for r in _results(projection.steps)] == ["done"]


def test_kiro_repeated_call_id_and_late_update_stay_one_observation() -> None:
    """A repeated call and a late result enrich its existing call, not a new tool."""
    events = [json.loads(line) for line in _lines("kiro-cli-stream.jsonl")]
    first_call = events[2]
    identity = events[4]
    answered = events[5]
    message = events[12]
    projection = shaped(HARNESS_SHAPES["kiro-cli"])().feed(
        [json.dumps(e) for e in [first_call, identity, first_call, message, answered]],
        finalize=True,
    )
    assert [c["function_name"] for c in _tool_calls(projection.steps)] == ["fs_write"]
    assert [r["content"] for r in _results(projection.steps)] == ["written"]


def test_v2_completed_tool_enriches_pending_call_arguments() -> None:
    """V2 can emit the tool input only when the pending call completes."""
    events = [
        {
            "type": "tool_use",
            "part": {
                "callID": "call-1",
                "tool": "shell",
                "state": {"status": "pending", "input": {}},
            },
        },
        {
            "type": "tool_use",
            "part": {
                "callID": "call-1",
                "tool": "shell",
                "state": {
                    "status": "completed",
                    "input": {"command": "echo hello"},
                    "output": "hello",
                },
            },
        },
        {"type": "step_finish", "part": {}},
    ]
    projection = shaped(HARNESS_SHAPES["opencode-v2"])().feed(
        [json.dumps(e) for e in events], finalize=True
    )
    [call] = _tool_calls(projection.steps)
    assert call["arguments"] == {"command": "echo hello"}
    assert [r["content"] for r in _results(projection.steps)] == ["hello"]


@pytest.mark.parametrize("harness", ["opencode-v2", "kiro-cli", "kiro-update"])
def test_failed_tool_lifecycle_carries_error_observation(harness: str) -> None:
    """The reported terminal failure is a tool observation, not a successful result."""
    if harness == "opencode-v2":
        events = [
            {
                "type": "tool_use",
                "part": {
                    "callID": "call-1",
                    "tool": "shell",
                    "state": {
                        "status": "error",
                        "input": {"command": "false"},
                        "error": "fixture failure",
                    },
                },
            },
            {"type": "step_finish", "part": {}},
        ]
    else:

        def update(kind: str, **values: object) -> dict:
            """Wrap the tool event in a Kiro session update."""
            return {
                "type": "sessionUpdate",
                "data": {
                    "update": {
                        "sessionUpdate": kind,
                        "toolCallId": "run_command_tooluse_1",
                        **values,
                    }
                },
            }

        call = update(
            "tool_call",
            title="Run",
            rawInput={"command": "false"},
            status="in_progress",
        )
        if harness == "kiro-update":
            events = [
                call,
                update(
                    "tool_call_update",
                    status="failed",
                    rawOutput={"message": "fixture failure"},
                ),
            ]
        else:
            events = [
                update(
                    "tool_call",
                    title="Run",
                    status="failed",
                    rawInput={"command": "false"},
                    rawOutput={"message": "fixture failure"},
                )
            ]
        harness = "kiro-cli"
    projection = shaped(HARNESS_SHAPES[harness])().feed(
        [json.dumps(e) for e in events], finalize=True
    )
    assert len(_tool_calls(projection.steps)) == 1
    assert [r["content"] for r in _results(projection.steps)] == [
        "[error] fixture failure"
    ]


def test_kiro_message_after_answered_tool_without_boundary_starts_new_step() -> None:
    """An answered Kiro call and the next message may lack a turn boundary."""
    events = [json.loads(line) for line in _lines("kiro-cli-stream.jsonl")]
    call, identity, answered, message = events[2], events[4], events[5], events[11]
    projection = shaped(HARNESS_SHAPES["kiro-cli"])().feed(
        [json.dumps(e) for e in [call, identity, answered, message]], finalize=True
    )
    tool, response = projection.steps
    assert [c["function_name"] for c in _tool_calls([tool])] == ["fs_write"]
    assert [r["content"] for r in _results([tool])] == ["written"]
    assert response["message"] == "Done"
    assert not response.get("tool_calls")


def test_lifecycle_updates_lookup_pending_call_without_ordered_list_scan() -> None:
    """An ID update finds its call without iterating the turn's ordered call list."""

    class NoScan(list):
        """The ordered list is for emission, not identity lookup."""

        def __iter__(self):
            raise AssertionError("lifecycle lookup scanned ordered calls")

    projector = shaped(HARNESS_SHAPES["kiro-cli"])()
    lines = _lines("kiro-cli-stream.jsonl")
    projector.feed(lines[2:4])
    ordered = projector.pending_calls
    with patch.object(projector, "pending_calls", NoScan(ordered)):
        projector.feed(lines[4:6])
    first = projector.feed([lines[10]], finalize=True)
    assert [c["function_name"] for c in _tool_calls(first.steps)] == ["fs_write"]
    assert [r["content"] for r in _results(first.steps)] == ["written"]
    second = projector.feed(lines[2:6], finalize=True)
    assert [c["function_name"] for c in _tool_calls(second.steps)] == ["fs_write"]
    assert [r["content"] for r in _results(second.steps)] == ["written"]


def test_kiro_result_falls_back_to_acp_content_blocks() -> None:
    """Kiro may report result text in content blocks instead of rawOutput."""
    events = [json.loads(line) for line in _lines("kiro-cli-stream.jsonl")]
    call, identity, answered = events[2], events[4], events[5]
    update = answered["data"]["update"]
    del update["rawOutput"]
    update["content"] = [
        {"type": "content", "content": {"type": "text", "text": "first"}},
        {"type": "content", "content": {"type": "text", "text": "second"}},
    ]
    projection = shaped(HARNESS_SHAPES["kiro-cli"])().feed(
        [json.dumps(e) for e in [call, identity, answered]], finalize=True
    )
    assert [r["content"] for r in _results(projection.steps)] == ["first\nsecond"]
