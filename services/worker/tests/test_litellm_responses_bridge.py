"""LiteLLM's Responses-to-chat bridge, run on codex's recorded turn-two history."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from litellm.responses.litellm_completion_transformation.transformation import (
    LiteLLMCompletionResponsesConfig,
)

_ITEMS = json.loads(
    (Path(__file__).parent / "data" / "codex_deepseek_turn2_items.json").read_text()
)["items"]


def _chat(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The chat messages the gateway sends a bridged provider, such as DeepSeek."""
    bridge = LiteLLMCompletionResponsesConfig
    messages = bridge._transform_response_input_param_to_chat_completion_message(
        input=cast(Any, items)
    )
    return [dict(message) for message in messages]


def _single_call(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The recorded history cut to one call, its text and its one result."""
    first = items[1]["call_id"]
    return [
        item
        for item in items
        if item.get("call_id", first) == first
        or (item["type"] == "message" and item.get("role") == "assistant")
    ]


@pytest.mark.parametrize(
    "items", [_ITEMS, _single_call(_ITEMS)], ids=["two_calls", "one_call"]
)
def test_tool_results_follow_the_assistant_message_that_called_them(
    items: list[dict[str, Any]],
) -> None:
    """DeepSeek 400s unless a tool_calls message is followed by its results."""
    messages = _chat(items)
    callers = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert len(callers) == 1, messages
    at = callers[0]
    ids = {call["id"] for call in messages[at]["tool_calls"]}
    following = messages[at + 1 : at + 1 + len(ids)]
    assert [m.get("role") for m in following] == ["tool"] * len(ids), messages
    assert {m.get("tool_call_id") for m in following} == ids
    assert not any(m.get("role") == "assistant" for m in messages[at + 1 :]), messages
