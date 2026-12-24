"""Pins for harbor-patches#102 (`antigravity_cli` reasoning token totals), read
from the installed Harbor so a pin move losing them fails before deploy."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

# Unused here: AntigravityCli() imports litellm (~2 s) in parse_model_name, so
# importing it here makes collection, not the first test, pay that load.
import litellm  # noqa: F401


def _convert_stream(tmp_path: Path, *stream_events: dict[str, Any]) -> dict[str, Any]:
    """Run `populate_context_post_run` on *stream_events* and return `final_metrics`."""
    from harbor.agents.installed.antigravity_cli import AntigravityCli
    from harbor.models.agent.context import AgentContext

    (tmp_path / "antigravity-cli.trajectory.jsonl").write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "step_index": 0,
                "content": "do the task",
                "created_at": "2026-08-25T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "antigravity-stream.jsonl").write_text(
        "\n".join(json.dumps(event) for event in stream_events),
        encoding="utf-8",
    )
    AntigravityCli(
        logs_dir=tmp_path, model_name="gemini/gemini-3.5-flash"
    ).populate_context_post_run(AgentContext())
    return json.loads((tmp_path / "trajectory.json").read_text(encoding="utf-8"))[
        "final_metrics"
    ]


def _reasoning_total(final: dict[str, Any]) -> int | None:
    """Read the recorded reasoning total, leaving missing counts unset."""
    extra = final.get("extra") or {}
    return extra.get("total_reasoning_tokens")


def test_result_event_seals_agy_thinking_tokens(tmp_path: Path) -> None:
    """A `result` event seals `thinking_tokens` without inflating completion."""
    final = _convert_stream(
        tmp_path,
        {
            "event": "result",
            "result": {
                "conversation_id": "c1",
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "cache_read_tokens": 50,
                    "thinking_tokens": 63,
                },
            },
        },
    )
    assert final["total_completion_tokens"] == 100
    assert _reasoning_total(final) == 63


def test_repeated_steps_take_max_and_pin_completion_total(tmp_path: Path) -> None:
    """Repeated `step_update` records keep the per-step max and uninflated total."""
    final = _convert_stream(
        tmp_path,
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 1,
                "usage": {"input_tokens": 5, "output_tokens": 10, "thinking_tokens": 5},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 1,
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "thinking_tokens": 12,
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 1,
                "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 2,
                "usage": {
                    "input_tokens": 15,
                    "output_tokens": 30,
                    "thinking_tokens": 18,
                },
            },
        },
    )
    assert final["total_completion_tokens"] == 50
    assert _reasoning_total(final) == 30


def test_mixed_thinking_stream_preserves_reported_tokens(tmp_path: Path) -> None:
    """Partial streams keep reported `thinking_tokens` across omitted updates."""
    final = _convert_stream(
        tmp_path,
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 1,
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "thinking_tokens": 11,
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 1,
                "usage": {"input_tokens": 12, "output_tokens": 22},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 2,
                "usage": {"input_tokens": 8, "output_tokens": 14, "thinking_tokens": 4},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 3,
                "usage": {"input_tokens": 6, "output_tokens": 9},
            },
        },
    )
    assert final["total_completion_tokens"] == 45
    assert _reasoning_total(final) == 15


def test_absent_thinking_tokens_omit_extra_key(tmp_path: Path) -> None:
    """Streams with no `thinking_tokens` omit `total_reasoning_tokens` cleanly."""
    final = _convert_stream(
        tmp_path,
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "c1",
                "step_index": 1,
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "c1",
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        },
    )
    assert final["total_completion_tokens"] == 20
    assert "total_reasoning_tokens" not in (final.get("extra") or {})


def test_antigravity_is_recorded_and_priced_by_its_full_name(
    tmp_path: Path, monkeypatch
) -> None:
    """agy calls a gateway for `gemini-4-neon`; the trial keeps the full name."""
    from harbor.agents.installed import antigravity_cli
    from harbor.models.agent.context import AgentContext

    price = MagicMock(return_value=0.25)
    monkeypatch.setattr(antigravity_cli, "aggregate_cost_usd", price)
    records = (
        {"type": "USER_INPUT", "step_index": 0, "content": "do the task"},
        {"type": "PLANNER_RESPONSE", "step_index": 1, "content": "done"},
    )
    (tmp_path / "antigravity-cli.trajectory.jsonl").write_text(
        "\n".join(map(json.dumps, records)), encoding="utf-8"
    )
    usage = {"input_tokens": 500, "output_tokens": 100}
    (tmp_path / "antigravity-stream.jsonl").write_text(
        json.dumps({"event": "result", "result": {"usage": usage}}), encoding="utf-8"
    )
    name = "openai/gemini-4-neon-high"
    context = AgentContext()
    antigravity_cli.AntigravityCli(
        logs_dir=tmp_path, model_name=name
    ).populate_context_post_run(context)
    trace = json.loads((tmp_path / "trajectory.json").read_text(encoding="utf-8"))
    assert (trace["agent"]["model_name"], trace["steps"][1]["model_name"]) == (
        name,
        name,
    )
    assert price.call_args.args[:3] == (name, 500, 100)
    assert (context.n_input_tokens, context.cost_usd) == (500, 0.25)
