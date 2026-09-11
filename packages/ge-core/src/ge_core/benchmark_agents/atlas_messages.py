"""Atlas request-history policies ported from MIT-licensed source.
See ``PORTS.md`` for attribution and intentional Python differences.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

TOOL_RESULT_TRUNCATE_THRESHOLD = 1500
COMPACT_KEEP_FULL_TURNS = 2


def _joined_text(content: list[Any]) -> str:
    return "".join(
        text
        if isinstance(block, dict) and isinstance(text := block.get("text"), str)
        else ""
        for block in content
    )


def _serialized_content_text(content: list[Any]) -> str:
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block, dict):
            parts.append(json.dumps(block, ensure_ascii=False))
        else:
            parts.append("Unable to parse tool call response")
    return "".join(parts)


def _truncate_text(full_text: str, cap: int, label: str) -> str:
    notice = f"[{label} truncated. Original was {len(full_text)} chars.]"
    separator = "\n\n"
    if len(notice) + len(separator) >= cap:
        return notice[:cap]
    prefix_length = cap - len(separator) - len(notice)
    return full_text[:prefix_length] + separator + notice


def cap_tool_content(content: list[Any], cap: int) -> list[Any]:
    copied = deepcopy(content)
    full_text = _serialized_content_text(copied)
    if len(full_text) <= cap:
        return copied
    return [{"type": "text", "text": _truncate_text(full_text, cap, "Tool output")}]


def cap_tool_result(result: dict[str, Any], cap: int) -> dict[str, Any]:
    """Cap the textual observation, including structured MCP output."""
    copied = deepcopy(result)
    content = copied.get("content")
    if not isinstance(content, list):
        return copied
    combined = deepcopy(content)
    structured = copied.get("structuredContent")
    if isinstance(structured, dict):
        combined.append(
            {
                "type": "text",
                "text": json.dumps(
                    {"structuredContent": structured}, ensure_ascii=False
                ),
            }
        )
    if len(_serialized_content_text(combined)) <= cap:
        return copied
    copied["content"] = cap_tool_content(combined, cap)
    copied.pop("structuredContent", None)
    return copied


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
        content = message.get("content")
        if (
            message.get("role") == "user"
            and isinstance(content, list)
            and any(
                isinstance(part, dict) and part.get("type") == "image_url"
                for part in content
            )
        ):
            message["content"] = [
                {
                    "type": "text",
                    "text": "[Deferred tool image omitted from compacted history]",
                }
            ]
            continue
        if message.get("role") != "tool":
            continue
        if isinstance(content, list):
            multipart = True
            if any(
                isinstance(part, dict) and part.get("type") == "image_url"
                for part in content
            ):
                content = [
                    part
                    for part in content
                    if not (isinstance(part, dict) and part.get("type") == "image_url")
                ]
                content.append(
                    {
                        "type": "text",
                        "text": "[Tool image omitted from compacted history]",
                    }
                )
                message["content"] = content
            content_text = _joined_text(content)
        else:
            multipart = False
            content_text = str(content or "")
        if len(content_text) <= TOOL_RESULT_TRUNCATE_THRESHOLD:
            continue
        truncated = _truncate_text(
            content_text,
            TOOL_RESULT_TRUNCATE_THRESHOLD,
            "Tool call output",
        )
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
