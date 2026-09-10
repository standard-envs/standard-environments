"""Atlas request-history policies ported from MIT-licensed source.
See ``PORTS.md`` for attribution and intentional Python differences.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, cast

TOOL_RESULT_TRUNCATE_THRESHOLD = 1500
COMPACT_KEEP_FULL_TURNS = 2


def _joined_text(content: list[dict[str, Any]]) -> str:
    return "".join(
        text if isinstance(text := block.get("text"), str) else "" for block in content
    )


def cap_tool_content(content: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    copied = deepcopy(content)
    full_text = _joined_text(copied)
    if len(full_text) <= cap:
        return copied
    suffix = (
        f"\n\n[Tool output truncated to {cap} chars. "
        f"Original was {len(full_text)} chars.]"
    )
    return [{"type": "text", "text": full_text[:cap] + suffix}]


def compact_messages(
    messages: list[dict[str, Any]], current_turn: int
) -> list[dict[str, Any]]:
    copied = deepcopy(messages)
    if current_turn <= COMPACT_KEEP_FULL_TURNS:
        return copied

    turn_starts = [
        index
        for index, message in enumerate(copied)
        if message.get("role") == "assistant" and message.get("tool_calls")
    ]
    turns_to_truncate = len(turn_starts) - COMPACT_KEEP_FULL_TURNS
    if turns_to_truncate <= 0:
        return copied
    truncate_before = turn_starts[turns_to_truncate]

    for message in copied[:truncate_before]:
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        multipart = isinstance(content, list)
        content_text = (
            _joined_text(cast(list[dict[str, Any]], content))
            if multipart
            else str(content or "")
        )
        if len(content_text) <= TOOL_RESULT_TRUNCATE_THRESHOLD:
            continue
        suffix = (
            "\n\n[Tool call output too large, truncated to 1500 chars. "
            f"Original was {len(content_text)} chars.]"
        )
        truncated = content_text[:TOOL_RESULT_TRUNCATE_THRESHOLD] + suffix
        message["content"] = (
            [{"type": "text", "text": truncated}] if multipart else truncated
        )
    return copied


def _strip_string_formats(value: Any) -> Any:
    if isinstance(value, list):
        return [_strip_string_formats(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _strip_string_formats(item)
            for key, item in value.items()
            if not (key == "format" and isinstance(item, str))
        }
    return value


def request_tools(tools: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    copied = deepcopy(tools)
    for tool in copied:
        tool["function"]["strict"] = False
    if model.startswith("fireworks_ai/"):
        return _strip_string_formats(copied)
    return copied


def request_messages(
    messages: list[dict[str, Any]], model: str
) -> list[dict[str, Any]]:
    copied = deepcopy(messages)
    has_system_message = any(message.get("role") == "system" for message in copied)
    if model == "openai/gpt-5" and not has_system_message:
        return [{"role": "system", "content": ""}, *copied]
    return copied
