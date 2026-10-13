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


@pytest.mark.parametrize("model", ["anthropic/claude-haiku-5.5", "vendor/new-reasoner"])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_openrouter_receives_the_selected_responses_effort(model, effort) -> None:
    """The deployed gateway config preserves effort even beyond LiteLLM's catalog."""
    import yaml
    from litellm.utils import get_optional_params

    config = yaml.safe_load(
        (Path(__file__).resolve().parents[3] / "infra/litellm/config.yaml").read_text()
    )
    params = config["model_list"][0]["litellm_params"]
    bridge = LiteLLMCompletionResponsesConfig
    request = bridge.transform_responses_api_request_to_chat_completion_request(
        model=model,
        input="Say hello",
        responses_api_request={"reasoning": {"effort": effort}},
        custom_llm_provider="openrouter",
    )
    outgoing = get_optional_params(
        model=model,
        custom_llm_provider="openrouter",
        reasoning_effort=request["reasoning_effort"],
        drop_params=config["litellm_settings"]["drop_params"],
        allowed_openai_params=params.get("allowed_openai_params"),
    )
    assert outgoing["reasoning_effort"] == effort


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_openrouter_receives_claude_code_adaptive_effort(effort) -> None:
    """Claude Code's adaptive effort survives the Anthropic-to-chat bridge."""
    from litellm.llms.anthropic.experimental_pass_through.adapters import transformation

    outgoing = {"model": "openrouter/anthropic/claude-haiku-5.5"}
    transformation.LiteLLMAnthropicMessagesAdapter()._translate_thinking_to_openai(
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}},
        outgoing,
        custom_llm_provider="openrouter",
    )
    assert outgoing["reasoning_effort"] == effort
