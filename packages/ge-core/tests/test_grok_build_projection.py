"""grok-build ACP-style JSONL (`agent/grok-build.txt`) -> live ATIF steps (414).

Moved from the browser's `projectGrokBuildFrames`. The retained fixture is an
auth-failure run: tracing log lines, two `available_commands` events, one error.
"""

from __future__ import annotations

import json
from pathlib import Path

from ge_cli_core.grok_build_projection import _USD_TICKS_PER_DOLLAR, GrokUsage
from ge_core.codex_projection import ProjectionState
from ge_core.grok_build_projection import (
    GrokBuildProjector,
    IncrementalGrokBuildProjector,
)

FIXTURE = Path(__file__).parent / "fixtures" / "grok-build-1.0.13-stream.txt"


def _line(**event: object) -> str:
    return json.dumps(event, separators=(",", ":"))


def test_projection_of_the_real_auth_failure_run() -> None:
    projection = GrokBuildProjector().project(FIXTURE.read_text().splitlines())
    assert projection.state is ProjectionState.SUPPORTED
    assert projection.agent["name"] == "grok-build"
    steps = projection.steps
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))
    statuses = [s for s in steps if s["message"].startswith("Status: ")]
    # 14 WARN + 2 ERROR tracing lines, ANSI stripped, timestamp dropped.
    assert len(statuses) == 16
    assert statuses[0]["message"] == (
        "Status: WARN Failed to fetch models: "
        'Auth("No auth credentials for cli-chat-proxy")'
    )
    assert statuses[0]["source"] == "system"
    assert statuses[-1]["message"].startswith("Status: ERROR error=Internal error")
    errors = [s for s in steps if s["message"].startswith("Error: Internal error")]
    # The JSON `error` event and the plain `Error:` line the CLI prints after it.
    assert len(errors) == 2
    assert errors[0]["source"] == "agent"
    assert not any("available_commands" in s["message"] for s in steps)


def test_text_deltas_coalesce_until_a_non_text_event() -> None:
    projector = IncrementalGrokBuildProjector()
    assert projector.feed_line(_line(type="text", data="A leap")) == []
    assert projector.has_pending
    assert projector.feed_line(_line(type="text", data=" year")) == []
    steps = projector.feed_line(_line(type="text", data=" has 366 days."))
    assert steps == []
    final = projector.feed([], finalize=True)
    assert [s["message"] for s in final.steps] == ["A leap year has 366 days."]
    assert final.steps[0]["source"] == "agent"
    assert not projector.has_pending


def test_a_tool_call_waits_for_its_update_then_carries_the_output() -> None:
    projector = IncrementalGrokBuildProjector()
    steps: list[dict] = []
    steps.extend(
        projector.feed_line(_line(type="text", data="Checking the workspace."))
    )
    steps.extend(
        projector.feed_line(
            _line(
                type="tool_call",
                toolCallId="shell-1",
                title="Run pwd",
                kind="execute",
                status="in_progress",
                toolName="run_terminal_command",
                rawInput={"command": "pwd"},
                content=[],
                locations=[],
            )
        )
    )
    # The text flushed when the call arrived; the call itself is still open.
    assert [s["message"] for s in steps] == ["Checking the workspace."]
    assert projector.has_pending
    steps.extend(
        projector.feed_line(
            _line(
                type="tool_call_update",
                toolCallId="shell-1",
                status="completed",
                content=[],
                rawOutput={"exit_code": 0, "output": "/app"},
                locations=[],
            )
        )
    )
    assert not projector.has_pending
    assert steps[1] == {
        "step_id": 2,
        "timestamp": None,
        "source": "agent",
        "message": "Run pwd",
        "tool_calls": [
            {
                "tool_call_id": "shell-1",
                "function_name": "run_terminal_command",
                "arguments": {"command": "pwd"},
            }
        ],
        "observation": {
            "results": [
                {
                    "source_call_id": "shell-1",
                    "content": '{"exit_code": 0, "output": "/app"}',
                }
            ]
        },
    }
    steps.extend(projector.feed_line(_line(type="text", data=" Done.")))
    assert projector.feed([], finalize=True).steps[0]["message"] == " Done."
    assert projector.next_step_id == 4


def test_an_unfinished_tool_call_flushes_with_no_result_recorded() -> None:
    projector = IncrementalGrokBuildProjector()
    projector.feed_line(
        _line(type="tool_call", toolCallId="t1", toolName="read_file", rawInput="x.py")
    )
    final = projector.feed([], finalize=True)
    assert final.steps[0]["tool_calls"][0]["arguments"] == {"raw_arguments": "x.py"}
    assert (
        final.steps[0]["observation"]["results"][0]["content"] == "[no output recorded]"
    )


def test_unrecognised_events_and_plain_lines_stay_visible_as_status() -> None:
    projector = IncrementalGrokBuildProjector()
    steps = projector.feed_line(_line(type="mystery", payload=1))
    assert (
        steps[0]["message"]
        == 'Status: Unrecognized grok event: {"type": "mystery", "payload": 1}'
    )
    steps = projector.feed_line("Error: something else happened")
    assert steps[0] == {
        "step_id": 2,
        "timestamp": None,
        "source": "system",
        "message": "Error: something else happened",
    }


def test_two_outstanding_calls_each_keep_their_own_update() -> None:
    """A second tool_call before the first update must not flush the first
    with no output, nor lose the first's update when it arrives."""
    projector = IncrementalGrokBuildProjector()
    assert (
        projector.feed_line(
            _line(type="tool_call", toolCallId="a", toolName="read", rawInput={"p": 1})
        )
        == []
    )
    assert (
        projector.feed_line(
            _line(type="tool_call", toolCallId="b", toolName="read", rawInput={"p": 2})
        )
        == []
    )
    steps = projector.feed_line(
        _line(
            type="tool_call_update",
            toolCallId="a",
            status="completed",
            content=[],
            rawOutput={"exit_code": 0, "output": "one"},
            locations=[],
        )
    )
    steps += projector.feed_line(
        _line(
            type="tool_call_update",
            toolCallId="b",
            status="completed",
            content=[],
            rawOutput={"exit_code": 0, "output": "two"},
            locations=[],
        )
    )
    assert [s["tool_calls"][0]["tool_call_id"] for s in steps] == ["a", "b"]
    outputs = [s["observation"]["results"][0]["content"] for s in steps]
    assert "one" in outputs[0] and "two" in outputs[1]
    assert "one" not in outputs[1]


#: A real grok 1.0.62 `security` step (job 15979071, 2026-10-19), cut verbatim: opening
#: text, two tool calls with a streamed `thought` between them, closing text, `end`.
FIXTURE_1062 = Path(__file__).parent / "fixtures" / "grok-build-1.0.62-stream.txt"


def test_a_1062_stream_shows_reasoning_and_no_unrecognised_events() -> None:
    """`thought`, `usage` and `end` are understood: the thought is the next call's
    reasoning, and the total is the `end` event's, as Harbor reads it."""
    lines = FIXTURE_1062.read_text().splitlines()
    projection = GrokBuildProjector().project(lines)
    messages = [s["message"] for s in projection.steps]
    assert not [m for m in messages if m.startswith("Status: Unrecognized")]
    reasoned = [s for s in projection.steps if "reasoning_content" in s]
    assert [s["reasoning_content"] for s in reasoned] == [
        "The skill file was truncated. I will read the remaining lines by line range."
    ]
    assert reasoned[0]["tool_calls"][0]["function_name"] == "run_terminal_command"
    assert projection.total_tokens == 1_208_871


def test_the_live_total_counts_calls_until_end_replaces_them() -> None:
    """Before `end` the total is the calls so far; `end` then stands, as in Harbor."""
    lines = FIXTURE_1062.read_text().splitlines()
    projector = IncrementalGrokBuildProjector()
    assert projector.feed(lines[:-1]).total_tokens == 14_796 + 21_421 + 69_757
    late_call = _line(
        type="usage",
        usage={
            "input_tokens": 100,
            "output_tokens": 10,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0,
        },
    )
    assert projector.feed([lines[-1], late_call]).total_tokens == 1_208_871


def test_a_restored_total_carries_until_end() -> None:
    """A restore seeds `total_usage`; later calls add to it and `end` replaces it."""
    lines = FIXTURE_1062.read_text().splitlines()
    projector = IncrementalGrokBuildProjector(next_step_id=9)
    projector.total_usage = {"total_tokens": 500_000}
    assert projector.feed([lines[35]]).total_tokens == 500_000 + 21_421
    assert projector.feed([lines[-1]]).total_tokens == 1_208_871


def test_live_cost_is_estimated_until_grok_reports_it() -> None:
    """Calls are priced in the shared shape; then the `end` reported cost wins."""
    seen: list[tuple[str | None, dict]] = []

    def estimate(model: str | None, usage: dict) -> float:
        """Record what the projector priced."""
        seen.append((model, usage))
        return 0.5

    lines = FIXTURE_1062.read_text().splitlines()
    projector = IncrementalGrokBuildProjector(estimate_cost=estimate)
    assert projector.feed(lines[:-1]).estimated_cost_usd == 0.5
    assert seen[-1][1] == {
        "input_tokens": 5_039 + 9_600 + 20_179 + 1_152 + 362 + 69_376,
        "cached_input_tokens": 9_600 + 1_152 + 69_376,
        "cache_write_input_tokens": 0,
        "output_tokens": 157 + 90 + 19,
        "total_tokens": 14_796 + 21_421 + 69_757,
    }
    assert projector.feed([lines[-1]]).estimated_cost_usd == 0.730674


def test_a_partial_reported_cost_is_not_shown() -> None:
    """An `end` marking its cost partial gives no cost, as Harbor reads it."""
    projector = IncrementalGrokBuildProjector(estimate_cost=lambda _m, _u: 0.5)
    end = _line(
        type="end", total_cost_usd=3.0, cost_is_partial=True, usage_is_incomplete=True
    )
    assert projector.feed([end]).estimated_cost_usd is None


def test_an_error_after_a_thought_closes_the_turn_with_its_totals() -> None:
    """An `error` ends the run as `end` does: the thought shows, nothing stays open."""
    projector = IncrementalGrokBuildProjector(estimate_cost=lambda _m, _u: 0.5)
    error = _line(
        type="error",
        message="Internal error",
        usage={
            "input_tokens": 40,
            "output_tokens": 2,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0,
        },
        total_cost_usd=0.01,
    )
    steps = projector.feed_line(_line(type="thought", data="Checking the diff."))
    steps += projector.feed_line(error)
    assert not projector.has_pending
    assert [s.get("reasoning_content") for s in steps] == ["Checking the diff.", None]
    assert steps[-1]["message"] == "Error: Internal error"
    snapshot = projector.feed([])
    assert (snapshot.total_tokens, snapshot.estimated_cost_usd) == (42, 0.01)


def test_a_plain_line_after_a_thought_leaves_nothing_pending() -> None:
    """A tracing line closes the turn as text does, so the tail can commit past it."""
    projector = IncrementalGrokBuildProjector()
    steps = projector.feed_line(_line(type="thought", data="Reading the skill."))
    steps += projector.feed_line("2026-10-19T21:57:36.249353Z  WARN session reaped")
    assert not projector.has_pending
    assert [s.get("reasoning_content") for s in steps] == ["Reading the skill.", None]
    assert steps[-1]["message"] == "Status: WARN session reaped"


def test_an_unknown_event_after_a_thought_leaves_nothing_pending() -> None:
    """Every step that ends a turn closes the pending thought, not only `end`."""
    projector = IncrementalGrokBuildProjector()
    steps = projector.feed_line(_line(type="thought", data="Planning the review."))
    steps += projector.feed_line(_line(type="mystery", payload=1))
    assert not projector.has_pending
    assert [s.get("reasoning_content") for s in steps] == ["Planning the review.", None]


def test_the_copied_usage_model_matches_the_installed_harbor() -> None:
    """A Harbor pin bump that changes a bucket, a sum or the tick rate fails here."""
    from harbor.agents.installed.grok_build import GrokBuild
    from harbor.agents.installed.grok_build import GrokUsage as HarborUsage

    assert GrokUsage.model_json_schema() == HarborUsage.model_json_schema() | {
        "description": GrokUsage.__doc__
    }
    assert GrokUsage.model_config == HarborUsage.model_config
    assert _USD_TICKS_PER_DOLLAR == GrokBuild._USD_TICKS_PER_DOLLAR
    payloads = [
        {
            "input_tokens": 3,
            "output_tokens": 5,
            "cache_read_input_tokens": 7,
            "cache_creation_input_tokens": 11,
            "reasoning_tokens": 2,
            "unknown_bucket": 99,
        },
        {"input_tokens": 13, "output_tokens": 17},
    ]
    for model in (GrokUsage, HarborUsage):
        assert model.sum([]) is None
    ours, theirs = (
        model.sum([model.model_validate(payload) for payload in payloads])
        for model in (GrokUsage, HarborUsage)
    )
    assert ours is not None and theirs is not None
    assert ours.model_dump() == theirs.model_dump()
    assert (ours.prompt_tokens, ours.completion_tokens) == (
        theirs.prompt_tokens,
        theirs.completion_tokens,
    )
