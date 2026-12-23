from __future__ import annotations

import json

import pytest

from ge_cli_core.codex_projection import (
    MISSING_RESULT_KEY,
    CodexProjector,
    IncrementalCodexProjector,
    ProjectionState,
    TailLimitError,
    projector_for,
)


def _event(
    event_type: str, payload: dict, *, timestamp: str = "2026-08-19T00:00:00Z"
) -> str:
    return json.dumps(
        {"timestamp": timestamp, "type": event_type, "payload": payload},
        separators=(",", ":"),
    )


def _message(role: str, text: str, *, timestamp: str) -> str:
    return _event(
        "response_item",
        {"type": "message", "role": role, "content": [{"text": text}]},
        timestamp=timestamp,
    )


def test_codex_projection_matches_harbor_grouping_and_metrics() -> None:
    estimates: list[tuple[str | None, dict]] = []

    def estimate(model: str | None, usage: dict) -> float:
        estimates.append((model, usage))
        return 0.0123

    lines = [
        _event(
            "session_meta",
            {"cli_version": "0.147.0", "originator": "codex_exec", "cwd": "/workspace"},
        ),
        _message("developer", "Platform instructions.", timestamp="t1"),
        _message("user", "Inspect the sample.", timestamp="t2"),
        _event("turn_context", {"model": "gpt-5-mini"}),
        _message("assistant", "I will inspect it.", timestamp="t3"),
        _event(
            "response_item",
            {"type": "function_call", "call_id": "call-1", "name": "read_file"},
        ),
        _event(
            "response_item",
            {"type": "function_call_output", "call_id": "call-1", "output": "ok"},
        ),
        _event(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 800,
                        "output_tokens": 100,
                        "total_tokens": 1100,
                    }
                },
            },
        ),
        _message("assistant", "The sample is valid.", timestamp="t4"),
        _event("event_msg", {"type": "task_complete"}),
    ]

    projected = CodexProjector(estimate_cost=estimate).project(lines)

    assert projected.state is ProjectionState.SUPPORTED
    assert projected.agent == {
        "name": "codex",
        "version": "0.147.0",
        "model_name": "gpt-5-mini",
        "extra": {"originator": "codex_exec", "cwd": "/workspace"},
    }
    assert [step["source"] for step in projected.steps] == [
        "system",
        "user",
        "agent",
        "agent",
    ]
    assert [step["message"] for step in projected.steps] == [
        "Platform instructions.",
        "Inspect the sample.",
        "I will inspect it.",
        "The sample is valid.",
    ]
    assert [step["step_id"] for step in projected.steps] == [1, 2, 3, 4]
    assert projected.steps[2]["tool_calls"] == [
        {
            "tool_call_id": "call-1",
            "function_name": "read_file",
            "arguments": {},
        }
    ]
    assert projected.steps[2]["observation"] == {
        "results": [{"source_call_id": "call-1", "content": "ok"}]
    }
    assert projected.total_tokens == 1100
    assert projected.estimated_cost_usd == 0.0123
    assert estimates == [
        (
            "gpt-5-mini",
            {
                "input_tokens": 1000,
                "cached_input_tokens": 800,
                "output_tokens": 100,
                "total_tokens": 1100,
            },
        )
    ]


def test_incremental_projection_preserves_pending_call_and_step_identity() -> None:
    projector = IncrementalCodexProjector(next_step_id=7)

    assert projector.feed_line(_message("assistant", "part one", timestamp="t1")) == []
    assert (
        projector.feed_line(
            _event("response_item", {"type": "custom_tool_call", "name": "shell"})
        )
        == []
    )
    emitted = projector.feed_line(_message("user", "next turn", timestamp="t2"))

    assert emitted == [
        {"step_id": 7, "timestamp": "t1", "source": "agent", "message": "part one"},
        {"step_id": 8, "timestamp": "t2", "source": "user", "message": "next turn"},
    ]
    assert projector.next_step_id == 9
    assert not projector.has_pending


def test_malformed_records_are_tolerated_only_outside_strict_tailing() -> None:
    assert CodexProjector().project(["not-json"]).steps == []

    with pytest.raises(TailLimitError, match="malformed JSON"):
        IncrementalCodexProjector().feed_line("not-json", strict=True)


def test_normal_mcp_result_is_rendered_for_its_pending_call() -> None:
    projector = IncrementalCodexProjector()
    projector.feed_line(
        _event(
            "response_item",
            {
                "type": "function_call",
                "call_id": "mcp-1",
                "name": "read_document",
                "arguments": '{"path":"report.xml"}',
            },
        )
    )

    projector.feed_line(
        _event(
            "event_msg",
            {
                "type": "mcp_tool_call_end",
                "call_id": "mcp-1",
                "invocation": {
                    "server": "files",
                    "tool": "read_document",
                    "arguments": {"path": "report.xml"},
                },
                "duration": {"secs": 0, "nanos": 3313167},
                "result": {
                    "Ok": {
                        "content": [
                            {"type": "text", "text": "first page"},
                            {"type": "text", "text": "second page"},
                        ],
                        "isError": False,
                    }
                },
            },
        ),
        strict=True,
    )

    emitted = projector.feed_line(
        _message("user", "continue", timestamp="t2"), strict=True
    )

    assert emitted[0]["observation"]["results"] == [
        {"source_call_id": "mcp-1", "content": "first page\nsecond page"}
    ]
    assert emitted[1]["message"] == "continue"


@pytest.mark.parametrize(
    "call_id,result",
    [
        ("unseen", {"Ok": {"content": [], "isError": False}}),
        (
            "mcp-1",
            {
                "Ok": {
                    "content": [{"type": "image", "text": "nope"}],
                    "isError": False,
                }
            },
        ),
    ],
    ids=["unseen-call", "malformed-result"],
)
def test_normal_mcp_result_ignores_unmatched_or_malformed_completion(
    call_id, result
) -> None:
    """A malformed or unmatched MCP completion adds no result to the call."""
    projector = IncrementalCodexProjector()
    projector.feed_line(
        _event(
            "response_item",
            {
                "type": "function_call",
                "call_id": "mcp-1",
                "name": "read_document",
                "arguments": '{"path":"report.xml"}',
            },
        )
    )

    assert (
        projector.feed_line(
            _event(
                "event_msg",
                {
                    "type": "mcp_tool_call_end",
                    "call_id": call_id,
                    "invocation": {
                        "server": "files",
                        "tool": "read_document",
                        "arguments": {},
                    },
                    "duration": {"secs": 0, "nanos": 3313167},
                    "result": result,
                },
            ),
            strict=True,
        )
        == []
    )

    emitted = projector.feed_line(
        _message("user", "continue", timestamp="t2"), strict=True
    )
    assert emitted[0]["observation"]["results"] == [
        {
            "source_call_id": "mcp-1",
            "content": "[no output recorded]",
            "extra": {MISSING_RESULT_KEY: True},
        }
    ]


def test_projector_registry_is_explicit() -> None:
    assert isinstance(projector_for("codex"), CodexProjector)
    assert projector_for("claude-code") is None


@pytest.mark.parametrize(
    "estimate",
    [
        lambda _model, _usage: float("nan"),
        lambda _model, _usage: -1.0,
        lambda _model, _usage: (_ for _ in ()).throw(RuntimeError("pricing down")),
    ],
)
def test_cost_estimation_is_best_effort(estimate) -> None:
    """An estimator that cannot price the run leaves the estimated cost unset."""
    projected = CodexProjector(estimate_cost=estimate).project(
        [
            _event("turn_context", {"model": "gpt-5-mini"}),
            _event(
                "event_msg",
                {
                    "type": "token_count",
                    "info": {"total_token_usage": {"total_tokens": 10}},
                },
            ),
        ]
    )

    assert projected.total_tokens == 10
    assert projected.estimated_cost_usd is None


def test_codex_carries_a_huge_message_and_mcp_result_whole() -> None:
    """A 3 MiB assistant message and a 3 MiB MCP result are never cut or noted."""
    big = "x" * (3 * 1024 * 1024)
    projector = IncrementalCodexProjector()
    steps = projector.feed_line(_message("assistant", big, timestamp="t1"), strict=True)
    projector.feed_line(
        _event(
            "response_item",
            {"type": "function_call", "call_id": "mcp-1", "name": "read_document"},
        )
    )
    end = _event(
        "event_msg",
        {
            "type": "mcp_tool_call_end",
            "call_id": "mcp-1",
            "invocation": {
                "server": "files",
                "tool": "read_document",
                "arguments": {"path": "report.xml"},
            },
            "duration": {"secs": 0, "nanos": 1},
            "result": {
                "Ok": {"content": [{"type": "text", "text": big}], "isError": False}
            },
        },
    )
    assert projector.feed_line(end, strict=True) == []
    steps += projector.feed([], finalize=True).steps
    results = [r for s in steps for r in s.get("observation", {}).get("results", [])]
    assert steps[0]["message"] == big
    assert results[0]["content"] == big


def test_codex_has_no_step_count_limit() -> None:
    """Past the old 10,000-step budget every step is still produced."""
    projector = IncrementalCodexProjector()
    line = _message("user", "hi", timestamp="t1")
    produced = sum(len(projector.feed_line(line)) for _ in range(10_050))
    assert produced + len(projector.feed([], finalize=True).steps) == 10_050


@pytest.mark.parametrize(
    ("kind", "output", "expected"),
    [
        (
            "function_call_output",
            [
                {
                    "type": "input_text",
                    "text": "Script completed\nWall time 0.1 seconds\nOutput:\nok",
                }
            ],
            "Script completed\nWall time 0.1 seconds\nOutput:\nok",
        ),
        (
            "custom_tool_call_output",
            [
                {"type": "input_text", "text": "Script completed"},
                {"type": "text", "text": "Wall time 0.0 seconds"},
            ],
            "Script completed\nWall time 0.0 seconds",
        ),
        (
            "function_call_output",
            [
                {"type": "input_text", "text": "preview"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
            json.dumps(
                [
                    {"type": "input_text", "text": "preview"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
                ],
                ensure_ascii=False,
            ),
        ),
        ("function_call_output", [], "[]"),
        (
            "function_call_output",
            [{"type": "input_text", "text": 42}],
            '[{"type": "input_text", "text": 42}]',
        ),
        (
            "function_call_output",
            [{"type": "input_text", "text": "ok"}, "raw"],
            '[{"type": "input_text", "text": "ok"}, "raw"]',
        ),
    ],
    ids=[
        "single-input-text",
        "multi-text-custom",
        "mixed-with-image",
        "empty-list",
        "non-string-text",
        "non-dict-item",
    ],
)
def test_list_tool_output_renders_text_only_lists_as_text(
    kind: str, output: list, expected: str
) -> None:
    """Text-only list outputs join with newlines; all other lists stay JSON."""
    projector = IncrementalCodexProjector()
    projector.feed_line(
        _event(
            "response_item",
            {"type": "function_call", "call_id": "c1", "name": "exec"},
        )
    )
    projector.feed_line(
        _event("response_item", {"type": kind, "call_id": "c1", "output": output})
    )
    [step] = projector.feed([], finalize=True).steps
    assert step["observation"]["results"] == [
        {"source_call_id": "c1", "content": expected}
    ]


def test_codex_projector_keeps_user_role_for_harbor_trial_parity() -> None:
    """Harbor trial preview ignores content_item_kinds so steps match Harbor."""
    line = _event(
        "response_item",
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "# AGENTS.md instructions"},
                {
                    "type": "input_text",
                    "text": "<environment_context></environment_context>",
                },
            ],
            "internal_chat_message_metadata_passthrough": {
                "content_item_kinds": [
                    "agents_md.instructions",
                    "environments.environment_context",
                ]
            },
        },
        timestamp="t1",
    )
    [step] = CodexProjector().project([line]).steps
    assert step["source"] == "user"
