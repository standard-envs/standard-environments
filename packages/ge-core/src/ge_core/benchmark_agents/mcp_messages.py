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
    if not isinstance(blocks, list) or not blocks:
        invalid = [{"type": "text", "text": "Invalid tool call result content"}]
        return [_tool_message(call_id, name, invalid)], []

    text_parts: list[dict[str, str]] = []
    image_parts: list[dict[str, Any]] = []
    for block in blocks:
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            text_parts.append({"type": "text", "text": block["text"] or " "})
        elif (
            isinstance(block, dict)
            and block.get("type") == "image"
            and isinstance(block.get("mimeType"), str)
            and isinstance(block.get("data"), str)
        ):
            image_parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{block['mimeType']};base64,{block['data']}"
                    },
                }
            )
        else:
            text_parts.append(
                {"type": "text", "text": "Unable to parse tool call response"}
            )

    if model.startswith("anthropic/"):
        content: list[dict[str, Any]] = [*text_parts, *image_parts]
        if image_parts and not text_parts:
            content.insert(0, {"type": "text", "text": " "})
        return [_tool_message(call_id, name, content)], []

    if image_parts and not text_parts:
        text_parts.append({"type": "text", "text": f"Image(s) returned by {name} tool"})
    deferred = [{"role": "user", "content": [part]} for part in image_parts]
    return [_tool_message(call_id, name, list(text_parts))], deferred
