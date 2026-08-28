from __future__ import annotations

import json

import pytest

import ge_core.codex_projection as projection_module
from ge_core.codex_projection import (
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


def test_projection_bounds_pending_content_and_step_count(monkeypatch) -> None:
    monkeypatch.setattr(projection_module, "MAX_PENDING_MESSAGE_BYTES", 3)
    projector = IncrementalCodexProjector()
    with pytest.raises(TailLimitError, match="pending message limit"):
        projector.feed_line(_message("assistant", "four", timestamp="t1"))

    monkeypatch.setattr(projection_module, "MAX_PREVIEW_STEPS", 0)
    with pytest.raises(TailLimitError, match="step limit"):
        IncrementalCodexProjector().feed_line(_message("user", "one", timestamp="t1"))

    finalize_only = IncrementalCodexProjector()
    with pytest.raises(TailLimitError, match="step limit"):
        finalize_only.feed(
            [_event("response_item", {"type": "function_call", "name": "shell"})],
            finalize=True,
        )


def test_projection_refuses_oversized_native_line(monkeypatch) -> None:
    monkeypatch.setattr(projection_module, "MAX_NATIVE_LINE_BYTES", 10)
    with pytest.raises(TailLimitError, match="line limit"):
        IncrementalCodexProjector().feed_line("{}" + "x" * 10)


def test_oversized_mcp_result_is_omitted_and_later_steps_continue(monkeypatch) -> None:
    monkeypatch.setattr(projection_module, "MAX_NATIVE_LINE_BYTES", 200)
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
    oversized = _event(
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
                    "content": [{"type": "text", "text": "x" * 500}],
                    "isError": False,
                }
            },
        },
    )

    assert projector.feed_line(oversized, strict=True) == []
    emitted = projector.feed_line(
        _message("user", "continue", timestamp="t2"), strict=True
    )

    assert emitted[0]["tool_calls"][0]["function_name"] == "read_document"
    assert emitted[0]["observation"]["results"] == [
        {
            "source_call_id": "mcp-1",
            "content": (
                f"[Tool result omitted from live preview: {len(oversized.encode())} "
                "bytes; download raw agent output for full retained evidence.]"
            ),
        }
    ]
    assert emitted[1]["message"] == "continue"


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
    projector = IncrementalCodexProjector()
    projector.feed_line(
        _event(
            "response_item",
            {"type": "function_call", "call_id": "mcp-1", "name": "read_document"},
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
        {"source_call_id": "mcp-1", "content": "[no output recorded]"}
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "type": "mcp_tool_call_end",
            "call_id": "mcp-1",
            "invocation": {
                "server": "files",
                "tool": "read_document",
                "arguments": {"path": "report.xml"},
            },
            "duration": {"secs": 0, "nanos": 3313167},
        },
        {
            "type": "mcp_tool_call_progress",
            "call_id": "mcp-1",
            "invocation": {
                "server": "files",
                "tool": "read_document",
                "arguments": {"path": "report.xml"},
            },
            "duration": {"secs": 0, "nanos": 3313167},
            "result": {
                "Ok": {
                    "content": [{"type": "text", "text": "x" * 500}],
                    "isError": False,
                }
            },
        },
        {
            "type": "mcp_tool_call_end",
            "call_id": "mcp-1",
            "invocation": {
                "server": "files",
                "tool": "read_document",
                "arguments": {"path": "report.xml"},
            },
            "duration": {"secs": 0, "nanos": 3313167},
            "result": {},
        },
    ],
    ids=["missing-result", "unknown-envelope", "missing-completion"],
)
def test_oversized_mcp_input_must_be_a_completed_result(monkeypatch, payload) -> None:
    monkeypatch.setattr(projection_module, "MAX_NATIVE_LINE_BYTES", 200)
    projector = IncrementalCodexProjector()
    projector.feed_line(
        _event(
            "response_item",
            {
                "type": "function_call",
                "call_id": "mcp-1",
                "name": "read_document",
            },
        )
    )

    with pytest.raises(TailLimitError, match="line limit"):
        projector.feed_line(_event("event_msg", payload), strict=True)


def test_oversized_mcp_result_cannot_synthesize_an_unseen_call(monkeypatch) -> None:
    monkeypatch.setattr(projection_module, "MAX_NATIVE_LINE_BYTES", 200)
    oversized = _event(
        "event_msg",
        {
            "type": "mcp_tool_call_end",
            "call_id": "unseen",
            "invocation": {
                "server": "files",
                "tool": "read_document",
                "arguments": {"path": "report.xml"},
            },
            "duration": {"secs": 0, "nanos": 3313167},
            "result": {
                "Ok": {
                    "content": [{"type": "text", "text": "x" * 500}],
                    "isError": False,
                }
            },
        },
    )

    with pytest.raises(TailLimitError, match="line limit"):
        IncrementalCodexProjector().feed_line(oversized, strict=True)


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
