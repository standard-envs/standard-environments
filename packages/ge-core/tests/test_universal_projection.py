"""One projector every harness streams through (414): shape rows pin the eight
CLIs with retained logs; the heuristic lift reads everything else."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ge_core import codex_projection, universal_projection
from ge_core.codex_projection import TailLimitError
from ge_core.harness_shapes import HARNESS_SHAPES
from ge_core.universal_projection import UniversalProjector, shaped

FIXTURES = Path(__file__).parent / "fixtures"
ANSI = re.compile(r"\x1b\[")


def _lines(name: str) -> list[str]:
    return (FIXTURES / name).read_text().splitlines()


def _tool_calls(steps: list[dict]) -> list[dict]:
    return [call for step in steps for call in step.get("tool_calls") or []]


def _results(steps: list[dict]) -> list[dict]:
    return [
        result
        for step in steps
        for result in (step.get("observation") or {}).get("results", [])
    ]


# Expectations derived from the raw logs with independent counting (see the
# fixture's event vocabulary), never from the projector's own output.
SHAPED = {
    "pi": dict(
        fixture="pi-stream.jsonl",
        tool_calls=24,  # toolCall blocks in assistant message_end events
        results=24,
        real_results=19,  # tool_execution_end events; the fifth turn is cut off
        user_steps=1,  # one message_end with role user
        first_tool="bash",
        agent_steps_min=4,  # turn_end events (a fifth turn is still open)
    ),
    "copilot-cli": dict(
        fixture="copilot-cli-stream.jsonl",
        tool_calls=2,
        results=2,
        agent_steps=3,  # assistant.message events
        model="sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66",
        final_prefix="Done",
        thinking_steps_min=1,
    ),
    "cline-cli": dict(
        fixture="cline-cli-stream.jsonl",
        tool_calls=6,  # content_end contentType=tool
        results=6,
        thinking_steps_min=1,
        any_contains="Submission recorded",
    ),
    "kimi-cli": dict(
        fixture="kimi-cli-stream.jsonl",
        tool_calls=2,
        results=2,
        first_tool="WriteFile",
        final_contains="Created",
    ),
    "kimi-code": dict(
        fixture="kimi-code-0.43.1-stream.jsonl",
        tool_calls=2,
        results=2,
        first_tool="Write",
        final_prefix="Created",
    ),
    "mimo": dict(
        fixture="mimo-stream.jsonl",
        tool_calls=2,
        results=2,
        tools=["write", "bash"],
        any_prefix="Created",
        total_tokens="step_finish",  # the sum of part.tokens.total, counted below
    ),
    "opencode": dict(
        fixture="opencode-stream.jsonl",
        tool_calls=3,
        results=3,
        tools=["bash", "write", "read"],
        any_prefix="Created",
        total_tokens="step_finish",
    ),
    "antigravity-cli": dict(
        fixture="antigravity-cli-stream.jsonl",
        tool_calls=41,  # 30 tool DONE + 11 tool ERROR step updates
        results=41,
        error_results=11,
        model="gemini-3.7-flash-medium",
        final_contains="Legal Evaluation",
    ),
}


@pytest.mark.parametrize("harness", sorted(SHAPED))
def test_shaped_fixture_projects_the_trajectory_the_log_describes(harness: str) -> None:
    want = SHAPED[harness]
    projector = shaped(HARNESS_SHAPES[harness])()
    projection = projector.feed(_lines(want["fixture"]), finalize=True)
    steps = projection.steps
    agent_steps = [s for s in steps if s["source"] == "agent"]
    calls = _tool_calls(steps)
    results = _results(steps)
    assert len(calls) == want["tool_calls"], [c["function_name"] for c in calls]
    assert len(results) == want["results"]
    assert all(r["content"] for r in results)
    if "tools" in want:
        assert [c["function_name"] for c in calls] == want["tools"]
    if "first_tool" in want:
        assert calls[0]["function_name"] == want["first_tool"]
    if "user_steps" in want:
        assert sum(1 for s in steps if s["source"] == "user") == want["user_steps"]
    if "agent_steps" in want:
        assert len(agent_steps) == want["agent_steps"]
    if "agent_steps_min" in want:
        assert len(agent_steps) >= want["agent_steps_min"]
    if "model" in want:
        assert projection.agent["model_name"] == want["model"]
    if "final_prefix" in want:
        assert agent_steps[-1]["message"].startswith(want["final_prefix"])
    if "final_contains" in want:
        assert want["final_contains"] in agent_steps[-1]["message"]
    if "any_prefix" in want:
        assert any(s["message"].startswith(want["any_prefix"]) for s in agent_steps)
    if "any_contains" in want:
        assert any(want["any_contains"] in s["message"] for s in agent_steps)
    if "real_results" in want:
        real = [r for r in results if not r["content"].startswith("[no result")]
        assert len(real) == want["real_results"]
    if "thinking_steps_min" in want:
        assert (
            sum(1 for s in agent_steps if s.get("reasoning_content"))
            >= want["thinking_steps_min"]
        )
    if "error_results" in want:
        assert (
            sum(1 for r in results if r["content"].startswith("[error]"))
            == want["error_results"]
        )
    if want.get("total_tokens") == "step_finish":
        counted = sum(
            json.loads(line)["part"]["tokens"]["total"]
            for line in _lines(want["fixture"])
            if line.startswith('{"type":"step_finish"')
        )
        assert counted > 0 and projection.total_tokens == counted
    elif "total_tokens" in want:
        assert projection.total_tokens == want["total_tokens"]
    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))
    assert all(step["message"] is not None for step in steps)


@pytest.mark.parametrize("harness", sorted(SHAPED))
def test_shaped_projection_is_the_same_fed_line_by_line(harness: str) -> None:
    lines = _lines(SHAPED[harness]["fixture"])
    whole = shaped(HARNESS_SHAPES[harness])().feed(lines, finalize=True)
    incremental = shaped(HARNESS_SHAPES[harness])()
    steps: list[dict] = []
    for line in lines:
        steps.extend(incremental.feed_line(line))
    steps.extend(incremental.feed([], finalize=True).steps)
    assert steps == whole.steps


@pytest.mark.parametrize(
    ("fixture", "tool_calls_min"),
    [
        ("pi-stream.jsonl", 19),
        ("copilot-cli-stream.jsonl", 2),
        ("kimi-cli-stream.jsonl", 2),
        ("cline-cli-stream.jsonl", 6),
        ("codex-0.150.1-exec-stream.jsonl", 20),
    ],
)
def test_heuristic_lift_reads_json_logs_it_has_never_seen(
    fixture: str, tool_calls_min: int
) -> None:
    projection = UniversalProjector().feed(_lines(fixture), finalize=True)
    calls = _tool_calls(projection.steps)
    assert len(calls) >= tool_calls_min
    assert all(c["function_name"] for c in calls)
    assert len(_results(projection.steps)) >= tool_calls_min
    assert any(s["message"] for s in projection.steps if s["source"] == "agent")


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("trae-agent-stream.txt", "LBO"),
        ("mini-swe-agent-2.4.6-stream.txt", "summary.csv"),
        ("openhands-stream.txt", "openhands"),
    ],
)
def test_heuristic_lift_turns_prose_logs_into_clean_paragraph_steps(
    fixture: str, expected: str
) -> None:
    projection = UniversalProjector().feed(_lines(fixture), finalize=True)
    steps = projection.steps
    assert len(steps) >= 3
    for step in steps:
        assert step["source"] == "agent"
        assert step["message"].strip()
        assert not ANSI.search(step["message"])
        assert re.search(r"[A-Za-z0-9]", step["message"])  # never decoration only
    assert any(expected in s["message"] for s in steps)


def test_prose_paragraphs_are_bounded_and_cut_with_a_note(monkeypatch) -> None:
    monkeypatch.setattr(universal_projection, "MAX_PARAGRAPH_CHARS", 64)
    projection = UniversalProjector().feed(["x" * 200], finalize=True)
    assert len(projection.steps) == 1
    assert projection.steps[0]["message"].startswith("x" * 64)
    assert "omitted from live preview" in projection.steps[0]["message"]


def test_universal_projection_refuses_a_line_beyond_the_supported_size(
    monkeypatch,
) -> None:
    monkeypatch.setattr(universal_projection, "MAX_SUPPORTED_OVERSIZED_LINE_BYTES", 16)
    with pytest.raises(TailLimitError, match="line limit"):
        UniversalProjector(native_line_limit=8).feed_line('{"type":"x"}' + "y" * 16)


def test_universal_projection_refuses_more_steps_than_the_preview_budget(
    monkeypatch,
) -> None:
    monkeypatch.setattr(universal_projection, "MAX_PREVIEW_STEPS", 2)
    with pytest.raises(TailLimitError, match="step limit"):
        shaped(HARNESS_SHAPES["pi"])().feed(_lines("pi-stream.jsonl"), finalize=True)


def test_limits_are_the_shared_codex_constants() -> None:
    assert universal_projection.MAX_PREVIEW_STEPS is codex_projection.MAX_PREVIEW_STEPS
    assert (
        universal_projection.MAX_SUPPORTED_OVERSIZED_LINE_BYTES
        is codex_projection.MAX_SUPPORTED_OVERSIZED_LINE_BYTES
    )


def test_a_partial_json_line_is_a_prose_step_not_a_crash() -> None:
    line = json.dumps({"type": "text", "part": {"text": "half"}})[:-4]
    steps = UniversalProjector().feed([line], finalize=True).steps
    assert len(steps) == 1 and steps[0]["message"].startswith('{"type"')


def test_shape_rows_only_name_paths_that_resolve_in_their_fixture() -> None:
    """A row is data; a typo in a path must fail here, not silently in production."""
    for harness, want in SHAPED.items():
        shape = HARNESS_SHAPES[harness]
        events = []
        for line in _lines(want["fixture"]):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        for kind, rule in shape.rules.items():
            matching = [e for e in events if shape.kind_of(e) == kind]
            assert matching, f"{harness}: rule {kind!r} matches no fixture event"
            for path in rule.paths():
                assert any(
                    universal_projection.resolve_path(e, path) is not None
                    for e in matching
                ), f"{harness}: {kind!r} path {path!r} resolves in no event"


def test_flush_idle_shows_prose_that_is_still_waiting_for_a_paragraph_break() -> None:
    projector = UniversalProjector()
    assert projector.feed_line("thinking out loud") == []
    assert projector.has_pending
    steps = projector.flush_idle()
    assert [s["message"] for s in steps] == ["thinking out loud"]
    assert not projector.has_pending
    assert projector.flush_idle() == []
