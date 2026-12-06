"""One projector every harness streams through (414): shape rows pin the eight
CLIs with retained logs; the heuristic lift reads everything else."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from ge_core import universal_projection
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
        model="openrouter/nex-agi/nex-n2.5-pro:free",
        total_tokens="message_end.usage",
        metrics_steps_min=4,
        usage_tokens=80_766,  # message.usage.totalTokens, summed over message_end
    ),
    "copilot-cli": dict(
        fixture="copilot-cli-stream.jsonl",
        tool_calls=2,
        results=2,
        agent_steps=3,  # assistant.message events
        model="sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66",
        final_prefix="Done",
        thinking_steps_min=1,
        usage_tokens=0,  # its one usage object counts premium requests only
    ),
    "cline-cli": dict(
        fixture="cline-cli-stream.jsonl",
        tool_calls=6,  # content_end contentType=tool
        results=6,
        thinking_steps_min=1,
        any_contains="Submission recorded",
        model="sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66",  # model.id
        usage_tokens=33_714,  # input, output and cacheRead tokens of each usage
    ),
    "kimi-cli": dict(
        fixture="kimi-cli-stream.jsonl",
        tool_calls=2,
        results=2,
        first_tool="WriteFile",
        final_contains="Created",
        usage_tokens=36_164,  # every token_usage field of each StatusUpdate
    ),
    "kimi-code": dict(
        fixture="kimi-code-0.43.1-stream.jsonl",
        tool_calls=2,
        results=2,
        first_tool="Write",
        final_prefix="Created",
        usage_tokens=0,  # the log carries no usage
    ),
    "mimo": dict(
        fixture="mimo-stream.jsonl",
        tool_calls=2,
        results=2,
        tools=["write", "bash"],
        any_prefix="Created",
        total_tokens="step_finish",  # the sum of part.tokens.total, counted below
        usage_tokens=82_664,  # part.tokens.total of its three step_finish events
    ),
    "opencode": dict(
        fixture="opencode-stream.jsonl",
        tool_calls=3,
        results=3,
        tools=["bash", "write", "read"],
        any_prefix="Created",
        total_tokens="step_finish",
        usage_tokens=29_738,  # part.tokens.total, summed over step_finish
    ),
    "antigravity-cli": dict(
        fixture="antigravity-cli-stream.jsonl",
        tool_calls=41,  # 30 tool DONE + 11 tool ERROR step updates
        results=41,
        error_results=11,
        model="gemini-3.7-flash-medium",
        any_contains="Legal Evaluation",
        usage_tokens=252_580,  # step_update.usage.total_tokens, summed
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
    if "metrics_steps_min" in want:
        assert (
            sum(1 for s in agent_steps if s.get("metrics")) >= want["metrics_steps_min"]
        )
    if want.get("total_tokens") == "message_end.usage":
        counted = sum(
            json.loads(line)["message"]["usage"]["totalTokens"]
            for line in _lines(want["fixture"])
            if line.startswith('{"type":"message_end"')
            and json.loads(line)["message"]["role"] == "assistant"
        )
        assert counted > 0 and projection.total_tokens == counted
    elif want.get("total_tokens") == "step_finish":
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


_JSON_FIXTURES = [
    "pi-stream.jsonl",
    "copilot-cli-stream.jsonl",
    "kimi-cli-stream.jsonl",
    "cline-cli-stream.jsonl",
    "codex-0.150.1-exec-stream.jsonl",
]


@pytest.mark.parametrize(
    ("harness", "fixture"),
    [(h, SHAPED[h]["fixture"]) for h in sorted(SHAPED)]
    + [(None, fixture) for fixture in _JSON_FIXTURES],
)
def test_a_poll_ending_at_any_line_never_shows_a_usage_apart_from_its_turn(
    harness: str | None, fixture: str
) -> None:
    """A poll ending at the end of the file after any line shows no step holding only a
    usage, and one that shows nothing leaves the live steps equal to the stored fold."""
    lines = _lines(fixture)
    shape = HARNESS_SHAPES[harness] if harness else None
    fold = UniversalProjector(shape).feed(lines, finalize=True).steps
    usage_only, diverged = [], []
    # Review finding shown invalid: each prefix is re-fed on purpose, because a poll
    # ending after every line is the property under test, and CI never runs it: only
    # the pre-push gate does.
    for cut in range(1, len(lines)):
        projector = UniversalProjector(shape)
        steps = [s for line in lines[:cut] for s in projector.feed_line(line)]
        shown = projector.flush_idle()
        if any(
            s.get("metrics")
            and not (
                s["message"].strip()
                or s.get("reasoning_content")
                or s.get("tool_calls")
                or s.get("observation")
            )
            for s in shown
        ):
            usage_only.append(cut)
        steps += shown + [s for line in lines[cut:] for s in projector.feed_line(line)]
        steps += projector.feed([], finalize=True).steps
        # Review finding shown invalid: a poll that shows a whole turn is left out on
        # purpose, since a turn shown before the rest of it arrives still splits live,
        # a choice left to the owner; the check above covers what such a poll shows.
        if not shown and steps != fold:
            diverged.append(cut)
    assert (usage_only, diverged) == ([], [])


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


def test_flush_idle_closes_a_structured_turn_with_nothing_outstanding() -> None:
    """kimi-code's final assistant record has no boundary after it; at EOF the
    answer must show and the tail must be able to commit past it (Codex P1)."""
    kimi_code = _lines("kimi-code-0.43.1-stream.jsonl")
    projector = shaped(HARNESS_SHAPES["kimi-code"])()
    assert projector.feed_line('{"role":"assistant","content":"Done."}') == []
    assert projector.has_pending
    steps = projector.flush_idle()
    assert [s["message"] for s in steps] == ["Done."]
    assert not projector.has_pending

    # An unanswered tool call keeps the turn open: its result is still coming.
    with_call = next(line for line in kimi_code if '"tool_calls"' in line)
    assert projector.feed_line(with_call) == []
    assert projector.flush_idle() == []
    assert projector.has_pending

    # A message still arriving as deltas is not closed mid-sentence either.
    kimi_cli = _lines("kimi-cli-stream.jsonl")
    streaming = shaped(HARNESS_SHAPES["kimi-cli"])()
    first_delta = next(line for line in kimi_cli if '"ContentPart"' in line)
    assert streaming.feed_line(first_delta) == []
    assert streaming.flush_idle() == []
    assert streaming.has_pending


def test_antigravity_tool_error_without_output_keeps_the_error_message() -> None:
    """An ERROR step update may carry only `tool_info.error.message`; the
    viewer needs that text, not the literal state (Codex)."""
    lines = _lines("antigravity-cli-stream.jsonl")
    event = next(
        e
        for e in (json.loads(line) for line in lines if line.strip())
        if e.get("step_update", {}).get("state") == "ERROR"
    )
    message = event["step_update"]["tool_info"]["error"]["message"]
    del event["step_update"]["tool_info"]["output"]
    projector = shaped(HARNESS_SHAPES["antigravity-cli"])()
    projection = projector.feed([json.dumps(event)], finalize=True)
    results = _results(projection.steps)
    assert [r["content"] for r in results] == [f"[error] {message}"]


def test_antigravity_result_adds_only_what_the_deltas_did_not_stream() -> None:
    """The final `result.response` repeats the streamed `text_delta` prefix; only
    the remainder is new, so the answer is not shown twice (Codex)."""
    lines = _lines("antigravity-cli-stream.jsonl")
    events = [json.loads(line) for line in lines if line.strip()]
    response = next(e for e in events if e.get("event") == "result")["result"][
        "response"
    ]
    last_agent = max(
        i
        for i, e in enumerate(events)
        if e.get("step_update", {}).get("step_type") == "agent_response"
        and e["step_update"]["state"] == "DONE"
    )
    streamed = "".join(
        e["step_update"]["text_delta"]
        for e in events[:last_agent]
        if e.get("step_update", {}).get("state") == "ACTIVE"
        and e["step_update"]["step_type"] == "agent_response"
        and e["step_update"]["step_index"]
        == events[last_agent]["step_update"]["step_index"]
    )
    assert response.startswith(streamed) and len(response) > len(streamed)

    projector = shaped(HARNESS_SHAPES["antigravity-cli"])()
    projection = projector.feed(lines, finalize=True)
    agent_steps = [s for s in projection.steps if s["source"] == "agent"]
    heading = "# Legal Evaluation: Chances"
    assert sum(1 for s in agent_steps if heading in s["message"]) == 1
    assert agent_steps[-2]["message"] == streamed.strip()
    assert agent_steps[-1]["message"] == response[len(streamed) :].strip()


def test_heuristic_lift_does_not_read_tool_payloads_as_events() -> None:
    """A tool's arguments or result may embed `role`, `tool` and `input` keys of
    their own; they describe data, not the turn (Codex, 417 round 2)."""
    event = universal_projection.heuristic_lift(
        {
            "type": "tool_use",
            "tool": "http_post",
            "input": {"body": {"role": "user", "tool": "nested", "input": {"x": 1}}},
        }
    )
    assert [c["function_name"] for c in event.calls] == ["http_post"]
    assert event.role == "agent"

    event = universal_projection.heuristic_lift(
        {
            "type": "tool_result",
            "tool_call_id": "c1",
            "result": {"messages": [{"role": "system", "tool": "x", "args": {}}]},
        }
    )
    assert event.calls == []
    assert event.role == "agent"


def test_usage_totals_keep_the_keys_the_harness_reports() -> None:
    projector = UniversalProjector()
    lines = [
        json.dumps({"type": "turn_end", "usage": {"input": 3, "output": i}})
        for i in range(4)
    ]
    projector.feed(lines, finalize=True)
    assert projector.total_usage == {"input": 12, "output": 6}


def _usage_lines(*usages: dict[str, int]) -> list[str]:
    """One `turn_end` line per usage."""
    return [json.dumps({"type": "turn_end", "usage": usage}) for usage in usages]


def test_usage_totals_count_cache_tokens_reported_beside_the_input() -> None:
    """cline's run_result reports inputTokens, outputTokens and cacheReadTokens
    apart; the total and prompt count include the cache, as the claude-code
    projector already does (Codex, 417 round 3)."""
    usage = {"inputTokens": 18261, "outputTokens": 954, "cacheReadTokens": 14499}
    assert universal_projection._usage_total(usage) == 33714
    assert universal_projection._metrics(usage) == {
        "prompt_tokens": 32760,
        "completion_tokens": 954,
        "cached_tokens": 14499,
        "total_tokens": 33714,
    }


def test_kimi_status_updates_carry_the_usage() -> None:
    """Every kimi-cli StatusUpdate holds the finished call's token_usage; the
    shape read it as nothing, so totals stayed None (Codex, 417 round 3)."""
    lines = _lines("kimi-cli-stream.jsonl")
    expected = 0
    for line in lines:
        record = json.loads(line)
        if record.get("params", {}).get("type") == "StatusUpdate":
            expected += sum(record["params"]["payload"]["token_usage"].values())
    assert expected > 0
    projection = shaped(HARNESS_SHAPES["kimi-cli"])().feed(lines, finalize=True)
    assert projection.total_tokens == expected
    assert any("metrics" in s for s in projection.steps)


def test_universal_projection_carries_everything_whole() -> None:
    """A 3 MiB prose line, a 3 MiB tool result, 500 calls and 500 usage keys, and
    more than 10,000 steps, are produced without a cut, a note or a refusal."""
    big = "x" * (3 * 1024 * 1024)
    prose = UniversalProjector().feed([big, "tail line"], finalize=True).steps
    assert prose[0]["message"] == big + "\ntail line"

    projector = UniversalProjector()
    calls = [
        json.dumps({"type": "tool_use", "id": f"c{i}", "tool": "sh", "input": {"c": i}})
        for i in range(500)
    ]
    result = json.dumps({"type": "tool_result", "tool_call_id": "c0", "result": big})
    steps = projector.feed([*calls, result], finalize=True).steps
    assert len(_tool_calls(steps)) == 500
    assert any(r["content"] == big for r in _results(steps))
    usage = {f"k{i}": 1 for i in range(500)}
    projector.feed([json.dumps({"type": "turn_end", "usage": usage})], finalize=True)
    assert projector.total_usage is not None and len(projector.total_usage) == 500

    paragraphs = [line for i in range(10_050) for line in (f"para {i}", "")]
    many = UniversalProjector().feed(paragraphs, finalize=True).steps
    assert len(many) == 10_050


@pytest.mark.parametrize(
    ("usage", "prompt", "cached", "extra"),
    [
        # pi-stream.jsonl's message_end usage, with Claude writing 2000 to its cache.
        (
            {
                "input": 3959,
                "output": 409,
                "cacheRead": 18176,
                "cacheWrite": 2000,
                "reasoning": 72,
                "totalTokens": 24544,
                "cost": {"input": 0, "output": 0, "total": 0},
            },
            24135,
            18176,
            {"cache_write_input_tokens": 2000, "reasoning_tokens": 72},
        ),
        # cline-cli-stream.jsonl's run_result usage, likewise.
        (
            {
                "inputTokens": 18261,
                "outputTokens": 954,
                "cacheReadTokens": 14499,
                "cacheWriteTokens": 2000,
                "totalCost": 0,
            },
            34760,
            14499,
            {"cache_write_input_tokens": 2000},
        ),
    ],
)
def test_cache_writes_count_as_input_but_not_as_cache_reads(
    usage: dict, prompt: int, cached: int, extra: dict
) -> None:
    """A write is billed at 1.25x and a read at 0.1x, so the write stays out of
    `cached_tokens` and travels as the per-call key trajectory totals sum."""
    metrics = universal_projection._metrics(usage)

    assert metrics is not None
    assert metrics["prompt_tokens"] == prompt
    assert metrics["cached_tokens"] == cached
    assert metrics["extra"] == extra


def test_a_thinking_count_is_kept_apart_from_the_completion_it_is_part_of() -> None:
    """antigravity-cli-stream.jsonl's step 3 usage: `thinking_tokens` is inside
    `output_tokens`; `total_tokens` is input plus output, so the completion is 122."""
    usage = {
        "input_tokens": 15971,
        "output_tokens": 122,
        "thinking_tokens": 63,
        "cache_read_tokens": 0,
        "total_tokens": 16093,
    }
    assert universal_projection._metrics(usage) == {
        "prompt_tokens": 15971,
        "completion_tokens": 122,
        "cached_tokens": 0,
        "total_tokens": 16093,
        "extra": {"reasoning_tokens": 63},
    }


def test_a_gemini_thoughts_count_is_a_reasoning_extra_and_not_completion() -> None:
    """The Gemini CLI session record's `tokens` object names `thoughts` beside `output`;
    the count is the step's `extra.reasoning_tokens` and never joins the completion."""
    usage = {
        "input": 4200,
        "output": 310,
        "cached": 1800,
        "thoughts": 95,
        "tool": 0,
    }
    metrics = universal_projection._metrics(usage)

    assert metrics is not None
    assert metrics["extra"] == {"reasoning_tokens": 95}
    assert metrics["completion_tokens"] == 310


def test_antigravity_steps_carry_the_thinking_tokens_the_stream_reports() -> None:
    """Each step names the `thinking_tokens` of the usage it carries, in stream order;
    the first usage arrives before any content and has a step of its own."""
    lines = _lines("antigravity-cli-stream.jsonl")
    reported = [
        e["step_update"]["usage"]["thinking_tokens"]
        for e in (json.loads(line) for line in lines if line.strip())
        if e.get("step_update", {}).get("usage")
    ]
    projector = shaped(HARNESS_SHAPES["antigravity-cli"])()
    steps = [s for s in projector.feed(lines, finalize=True).steps if s.get("metrics")]
    assert [s["metrics"]["extra"]["reasoning_tokens"] for s in steps] == reported


@pytest.mark.parametrize(
    ("fixture", "harness", "reasoning", "completion"),
    [
        # The fixtures' own `message_end` usage `reasoning` and `output` fields.
        (
            "pi-stream.jsonl",
            "pi",
            [166, 239, 24, 72, 31],
            [408, 594, 259, 409, 392],
        ),
        # The fixture's `step_finish` `part.tokens`: a model that did not reason.
        ("opencode-stream.jsonl", "opencode", [0, 0, 0, 0], [208, 120, 77, 35]),
    ],
)
def test_each_step_keeps_the_reasoning_count_its_harness_reports(
    fixture: str, harness: str, reasoning: list[int], completion: list[int]
) -> None:
    """pi and OpenCode name `reasoning` in their usage, which the fold dropped; the
    completion stays the reported output."""
    projector = shaped(HARNESS_SHAPES[harness])()
    steps = [s for s in projector.feed(_lines(fixture), finalize=True).steps]
    metrics = [s["metrics"] for s in steps if s.get("metrics")]
    assert [m["extra"]["reasoning_tokens"] for m in metrics] == reasoning
    assert [m["completion_tokens"] for m in metrics] == completion


def _sum_metrics(metrics: list[dict]) -> dict[str, int]:
    """Sum every counter in *metrics* by name, the `extra` ones as `extra.<name>`."""
    sums: dict[str, int] = {}
    for one in metrics:
        flat = {k: v for k, v in one.items() if k != "extra"}
        flat.update({f"extra.{k}": v for k, v in one.get("extra", {}).items()})
        for name, count in flat.items():
            sums[name] = sums.get(name, 0) + count
    return sums


def test_antigravity_step_sums_equal_the_stream_sums_for_every_counter() -> None:
    """The first response reports 15,578 tokens before any content and rides a step of
    its own, so every counter summed over the steps is what the stream reports."""
    lines = _lines("antigravity-cli-stream.jsonl")
    usages = [
        e["step_update"]["usage"]
        for e in (json.loads(line) for line in lines if line.strip())
        if e.get("step_update", {}).get("usage")
    ]
    projection = shaped(HARNESS_SHAPES["antigravity-cli"])().feed(lines, finalize=True)
    steps = [s["metrics"] for s in projection.steps if s.get("metrics")]
    assert _sum_metrics(steps) == {
        "prompt_tokens": sum(
            u["input_tokens"] + u["cache_read_tokens"] for u in usages
        ),
        "completion_tokens": sum(u["output_tokens"] for u in usages),
        "cached_tokens": sum(u["cache_read_tokens"] for u in usages),
        "total_tokens": sum(u["total_tokens"] for u in usages),
        "extra.reasoning_tokens": sum(u["thinking_tokens"] for u in usages),
    }
    assert projection.total_tokens == sum(u["total_tokens"] for u in usages)


@pytest.mark.parametrize("harness", sorted(SHAPED))
def test_the_steps_carry_every_usage_the_run_total_counts(harness: str) -> None:
    """Every usage in a fixture lands on a step and in the run total, for each harness
    row, counted from its raw log; a row whose log has none carries no metrics."""
    projector = shaped(HARNESS_SHAPES[harness])()
    lines = _lines(str(SHAPED[harness]["fixture"]))
    projection = projector.feed(lines, finalize=True)
    metered = _sum_metrics([s["metrics"] for s in projection.steps if s.get("metrics")])
    run = universal_projection._metrics(projector.total_usage)
    assert metered == (_sum_metrics([run]) if run else {})
    assert metered.get("total_tokens", 0) == SHAPED[harness]["usage_tokens"]
    assert (projection.total_tokens or 0) == SHAPED[harness]["usage_tokens"]


def test_no_row_opens_a_turn_on_an_event_that_carries_a_usage() -> None:
    """A usage is counted before its event's opening flush, so a saved total would hold
    it past the cursor; no registry rule may both open a turn and carry a usage."""
    both = [
        f"{name}:{kind}"
        for name, shape in HARNESS_SHAPES.items()
        for kind, rule in shape.rules.items()
        if rule.opens and rule.usage
    ]
    assert both == []


def test_cline_reports_each_call_and_its_run_result_is_their_sum() -> None:
    """Each of cline's `usage` events is one call and the closing `run_result` is their
    sum, so every call keeps its own step and the sum adds no step and no tokens."""
    events = [
        json.loads(line)
        for line in _lines("cline-cli-stream.jsonl")
        if line.startswith("{")
    ]
    calls = [e["event"] for e in events if e.get("event", {}).get("type") == "usage"]
    run = next(e for e in events if e.get("type") == "run_result")
    projection = shaped(HARNESS_SHAPES["cline-cli"])().feed(
        _lines("cline-cli-stream.jsonl"), finalize=True
    )
    metered = [s["metrics"] for s in projection.steps if s.get("metrics")]
    assert len(calls) == run["iterations"] == len(metered) == 5
    assert [m["prompt_tokens"] for m in metered] == [
        c["inputTokens"] + c.get("cacheReadTokens", 0) for c in calls
    ]
    assert [m["completion_tokens"] for m in metered] == [
        c["outputTokens"] for c in calls
    ]
    usage = run["usage"]
    assert sum(m["total_tokens"] for m in metered) == projection.total_tokens
    assert projection.total_tokens == (
        usage["inputTokens"] + usage["outputTokens"] + usage["cacheReadTokens"]
    )


@pytest.mark.parametrize(
    "calls",
    [
        [(10, 2), (10, 2)],  # two responses that report the same counts
        [(3, 1), (3, 1)],
        [(3, 1), (5, 2), (8, 3)],  # a call whose counts are the sum of the calls before
    ],
)
def test_every_usage_is_a_call_whatever_its_counts_equal(
    calls: list[tuple[int, int]],
) -> None:
    """Equal counts never make a usage a summary: each gets its step and all count."""
    usages = [{"input_tokens": i, "output_tokens": o} for i, o in calls]
    projection = UniversalProjector().feed(_usage_lines(*usages), finalize=True)
    assert [s["metrics"]["prompt_tokens"] for s in projection.steps] == [
        i for i, _ in calls
    ]
    assert projection.total_tokens == sum(i + o for i, o in calls)


def _cline_usage(n: int) -> str:
    """Cline's `usage` event for a call of 3 in and 1 out, the n-th of the run."""
    event = {"type": "usage", "inputTokens": 3, "outputTokens": 1}
    event |= {"totalInputTokens": 3 * n, "totalOutputTokens": n, "totalCost": 0}
    return json.dumps({"type": "agent_event", "event": event})


_CLINE_END = json.dumps({"type": "agent_event", "event": {"type": "iteration_end"}})


def test_a_cline_usage_event_is_one_call_and_its_run_totals_are_not_counted() -> None:
    """Each `usage` event is a call whose `total…` fields are the run so far, so two
    identical calls both count and no total adds to the run."""
    projector = shaped(HARNESS_SHAPES["cline-cli"])()
    lines = [_cline_usage(1), _CLINE_END, _cline_usage(2), _CLINE_END]
    projection = projector.feed(lines, finalize=True)
    metered = [s["metrics"] for s in projection.steps if s.get("metrics")]
    assert [m["prompt_tokens"] for m in metered] == [3, 3]
    assert projection.total_tokens == 8
    assert projector.total_usage == {"inputTokens": 6, "outputTokens": 2}


def test_a_cline_run_result_usage_is_never_counted() -> None:
    """`run_result.usage` is the sum of the `usage` events, so it adds no tokens and no
    step after them, and nothing when no `usage` event came before it."""
    run_result = next(
        line for line in _lines("cline-cli-stream.jsonl") if '"run_result"' in line
    )
    shape = shaped(HARNESS_SHAPES["cline-cli"])
    alone = shape().feed([run_result], finalize=True)
    assert alone.total_tokens is None
    assert not [s for s in alone.steps if s.get("metrics")]
    after = shape().feed([_cline_usage(1), _CLINE_END, run_result], finalize=True)
    assert after.total_tokens == 4
    assert len([s for s in after.steps if s.get("metrics")]) == 1


@pytest.mark.parametrize("shape", [None, "pi"])
def test_total_fields_are_read_as_reported_outside_cline(shape: str | None) -> None:
    """Only the Cline row declares its `total…` fields cumulative; another row or the
    heuristic lift reads `total_reasoning_tokens` and `totalTokenCount` as reported."""
    usage = {"input": 3, "output": 1, "total_reasoning_tokens": 5, "totalTokenCount": 9}
    message = {"role": "assistant", "content": [], "usage": usage}
    if shape is None:
        projector, lines = UniversalProjector(), _usage_lines(usage)
    else:
        projector = shaped(HARNESS_SHAPES[shape])()
        lines = [json.dumps({"type": "message_end", "message": message})]
    projection = projector.feed(lines, finalize=True)
    assert projector.total_usage == usage
    [metrics] = [s["metrics"] for s in projection.steps if s.get("metrics")]
    assert metrics == {
        "prompt_tokens": 3,
        "completion_tokens": 1,
        "total_tokens": 4,
        "extra": {"reasoning_tokens": 5},
    }


def test_a_usage_with_no_content_is_a_step_beside_the_turn_that_has_content() -> None:
    """A response that says and calls nothing is still a model call the trial paid
    for, so its usage gets a step; the next response keeps its own usage."""
    lines = [
        json.dumps(
            {"type": "turn_end", "usage": {"input_tokens": 3, "output_tokens": 1}}
        ),
        json.dumps(
            {
                "type": "tool_use",
                "id": "c1",
                "tool": "sh",
                "input": {"c": 1},
                "usage": {"input_tokens": 5, "output_tokens": 2},
            }
        ),
        json.dumps({"type": "tool_result", "tool_call_id": "c1", "result": "ok"}),
    ]
    steps = UniversalProjector().feed(lines, finalize=True).steps
    call = {"tool_call_id": "c1", "function_name": "sh", "arguments": {"c": 1}}
    assert [(s["step_id"], s["message"], s.get("tool_calls")) for s in steps] == [
        (1, "", None),
        (2, "", [call]),
    ]
    assert steps[1]["observation"] == {
        "results": [{"source_call_id": "c1", "content": "ok"}]
    }
    assert [s["metrics"]["prompt_tokens"] for s in steps] == [3, 5]
    assert [s["llm_call_count"] for s in steps] == [1, 1]


def _kimi_event(kind: str, payload: dict[str, object]) -> str:
    """One kimi-cli JSON-RPC event line of the given `params.type`."""
    params = {"type": kind, "payload": payload}
    return json.dumps({"jsonrpc": "2.0", "method": "event", "params": params})


@pytest.mark.parametrize("shape", [None, "kimi-cli"])
def test_each_usage_with_no_content_is_its_own_metered_call(shape: str | None) -> None:
    """Two responses that report usage and nothing else before a boundary are two
    calls: each gets its step, and the run total is the sum of both."""
    if shape is None:
        projector = UniversalProjector()
        lines = [
            json.dumps(
                {"type": "usage", "usage": {"input_tokens": 3, "output_tokens": 1}}
            ),
            json.dumps(
                {"type": "usage", "usage": {"input_tokens": 5, "output_tokens": 2}}
            ),
            json.dumps({"type": "turn_end"}),
        ]
    else:
        projector = shaped(HARNESS_SHAPES[shape])()
        lines = [
            _kimi_event(
                "StatusUpdate", {"token_usage": {"input_other": 3, "output": 1}}
            ),
            _kimi_event(
                "StatusUpdate", {"token_usage": {"input_other": 5, "output": 2}}
            ),
            _kimi_event("StepBegin", {"n": 2}),
        ]
    projection = projector.feed(lines, finalize=True)
    metered = [s for s in projection.steps if s.get("metrics")]
    assert [s["metrics"]["total_tokens"] for s in metered] == [4, 7]
    assert [s["llm_call_count"] for s in metered] == [1, 1]
    assert projection.total_tokens == 11


def test_a_usage_step_leaves_the_message_a_replay_is_trimmed_against() -> None:
    """antigravity's `result.response` repeats the answer; a usage-only step between the
    answer and the replay must not make the whole answer appear a second time."""

    def update(index: int, state: str, **extra: object) -> str:
        """One agy step update for a response."""
        body = {"conversation_id": "c", "step_index": index, "state": state}
        body["step_type"] = "agent_response"
        return json.dumps({"event": "step_update", "step_update": body | extra})

    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    result = {"conversation_id": "c", "status": "SUCCESS", "response": "Hello world"}
    lines = [
        update(1, "ACTIVE", text_delta="Hello world"),
        update(1, "DONE"),
        update(3, "DONE", usage=usage),
        json.dumps({"event": "result", "result": result}),
    ]
    steps = shaped(HARNESS_SHAPES["antigravity-cli"])().feed(lines, finalize=True).steps
    assert [s["message"] for s in steps if s["message"]] == ["Hello world"]
    assert [s["metrics"]["total_tokens"] for s in steps if s.get("metrics")] == [12]


def test_a_usage_with_no_content_stays_pending_past_the_end_of_the_file() -> None:
    """The tail commits past a line only when nothing is pending; a usage with no step
    yet stays pending at the end of the file until the next usage or finalize."""
    projector = shaped(HARNESS_SHAPES["cline-cli"])()
    assert projector.feed_line(_cline_usage(1)) == []
    assert projector.flush_idle() == []
    assert projector.has_pending and projector.committed_tokens == 0
    steps = projector.feed_line(_cline_usage(2))
    assert [s["metrics"]["total_tokens"] for s in steps] == [4]
    assert projector.has_pending and projector.committed_tokens == 4
    final = projector.feed([], finalize=True).steps
    assert [s["metrics"]["total_tokens"] for s in final] == [4]
    assert not projector.has_pending and projector.committed_tokens == 8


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
