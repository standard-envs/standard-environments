import json
from typing import Any


def _tool_message(
    call_id: str, name: str, content: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": content,
    }


def mcp_result_messages(
    result: dict[str, Any], call_id: str, name: str, model: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Format one raw MCP result without normalizing image payloads."""
    blocks = result.get("content")
    structured = result.get("structuredContent")
    if not isinstance(blocks, list):
        invalid = [{"type": "text", "text": "Invalid tool call result content"}]
        return [_tool_message(call_id, name, invalid)], []

    text_parts: list[dict[str, str]] = []
    ordered_parts: list[dict[str, Any]] = []
    has_images = False
    for block in blocks:
        part: dict[str, Any]
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            part = {"type": "text", "text": block["text"] or " "}
        elif (
            isinstance(block, dict)
            and block.get("type") == "image"
            and isinstance(block.get("mimeType"), str)
            and isinstance(block.get("data"), str)
        ):
            has_images = True
            part = {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{block['mimeType']};base64,{block['data']}"
                },
            }
        elif isinstance(block, dict) and block.get("type") in {
            "resource",
            "resource_link",
            "audio",
        }:
            part = {"type": "text", "text": json.dumps(block, ensure_ascii=False)}
        else:
            part = {"type": "text", "text": "Unable to parse tool call response"}
        ordered_parts.append(part)
        if part["type"] == "text":
            text_parts.append(part)

    if isinstance(structured, dict):
        part = {
            "type": "text",
            "text": json.dumps({"structuredContent": structured}, ensure_ascii=False),
        }
        ordered_parts.append(part)
        text_parts.append(part)

    if result.get("isError") is True:
        error = {"type": "text", "text": "[Tool error]"}
        ordered_parts.insert(0, error)
        text_parts.insert(0, error)

    if not ordered_parts:
        blank = {"type": "text", "text": " "}
        ordered_parts.append(blank)
        text_parts.append(blank)

    if model.startswith("anthropic/"):
        if has_images and not text_parts:
            ordered_parts.insert(0, {"type": "text", "text": " "})
        return [_tool_message(call_id, name, ordered_parts)], []

    if has_images and not text_parts:
        text_parts.append({"type": "text", "text": f"Image(s) returned by {name} tool"})
    deferred = [{"role": "user", "content": ordered_parts}] if has_images else []
    return [_tool_message(call_id, name, list(text_parts))], deferred
