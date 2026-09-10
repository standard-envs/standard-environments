"""Pure Harbor port of Archipelago's Apache-2.0 Toolbelt context policy.
See ``PORTS.md`` for pinned-source attribution and Harbor adaptations.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy

from litellm import get_model_info, token_counter

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"

TRIGGER_FRACTION = 0.70
KEEP_RECENT_MESSAGES = 10
DEFAULT_MAX_TOKENS = 128_000

MAX_RESULT_TOKENS = 24_000
HEAD_CHARS = 20_000
TAIL_CHARS = 5_000
ABSOLUTE_MAX_CHARS = 100_000

SUMMARY_PROMPT = (
    "Summarize this AI agent's work session into a compact reasoning state.\n\n"
    "{conversation}\n\n"
    "Create a structured summary:\n\n"
    "## Task & Goal\n"
    "What is the agent trying to accomplish?\n\n"
    "## Progress\n"
    "- Actions taken and key results\n"
    "- Important discoveries\n\n"
    "## Current State\n"
    "- Where is the agent now?\n"
    "- What are the next steps?\n\n"
    "## Key Details\n"
    "- File paths, function names, values\n"
    "- Error messages (exact text)\n"
    "- URLs, IDs, configuration\n\n"
    "Be specific. Include concrete values needed to continue."
)

Complete = Callable[[str], Awaitable[object]]


def _positive_token_limit(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _model_token_limit(model: str) -> int:
    try:
        model_info = get_model_info(model)
    except Exception:
        return DEFAULT_MAX_TOKENS

    if not isinstance(model_info, dict):
        return DEFAULT_MAX_TOKENS

    primary = model_info.get("max_input_tokens")
    if primary is not None:
        return _positive_token_limit(primary) or DEFAULT_MAX_TOKENS
    fallback = model_info.get("max_tokens")
    if fallback is not None:
        return _positive_token_limit(fallback) or DEFAULT_MAX_TOKENS
    return DEFAULT_MAX_TOKENS


def _message_token_count(model: str, messages: list[dict]) -> int:
    try:
        return token_counter(model=model, messages=messages)
    except Exception:
        total_chars = sum(
            len(content)
            for message in messages
            if isinstance((content := message.get("content")), str)
        )
        return total_chars // 4


def _safe_cut_index(messages: list[dict], target_keep: int) -> int:
    if len(messages) <= target_keep:
        return 0
    cut_index = len(messages) - target_keep
    while cut_index > 0 and messages[cut_index].get("role") == "tool":
        cut_index -= 1
    return cut_index


def _format_tool_calls(tool_calls: object) -> str:
    lines = ["Tool calls:"]
    if not isinstance(tool_calls, list):
        return "\n".join(lines)

    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            continue
        function = tool_call.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name", "unknown")
        arguments = function.get("arguments", "{}")
        if not isinstance(arguments, str):
            arguments = str(arguments)
        if len(arguments) > 200:
            arguments = arguments[:200] + "..."
        lines.append(f"  - {name}({arguments})")
    return "\n".join(lines)


def _format_messages(messages: list[dict]) -> str:
    parts: list[str] = []
    for message in messages:
        role_value = message.get("role", "")
        role = role_value if isinstance(role_value, str) else str(role_value)
        raw_content = message.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        if isinstance(raw_content, list):
            content = "\n".join(
                block["text"]
                for block in raw_content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        if len(content) > 2_000:
            content = content[:2_000] + "\n[truncated]"

        if role == "tool":
            name = message.get("name", "unknown")
            if len(content) > 1_000:
                content = content[:1_000] + "\n[truncated]"
            parts.append(f"**TOOL ({name})**: {content}")
        elif role == "assistant":
            tool_calls = message.get("tool_calls")
            if tool_calls:
                formatted_calls = _format_tool_calls(tool_calls)
                if content:
                    parts.append(f"**ASSISTANT**: {content}\n{formatted_calls}")
                else:
                    parts.append(f"**ASSISTANT**: {formatted_calls}")
            else:
                parts.append(f"**ASSISTANT**: {content}")
        else:
            parts.append(f"**{role.upper()}**: {content}")
    return "\n\n".join(parts)


def _summary_output(
    system_messages: list[dict], recent: list[dict], summary: str
) -> list[dict]:
    content_parts = [f"## Summary of Previous Work\n\n{summary}"]
    if recent:
        content_parts.append(f"## Recent Activity\n\n{_format_messages(recent)}")
    content = "\n\n---\n\n".join(content_parts)
    content += "\n\n---\n\nContinue from this state."
    return [*system_messages, {"role": "user", "content": content}]


class ReSumContext:
    """Maintain the successful running summary for a compact model context."""

    def __init__(self, model: str):
        self.model = model
        self.running_summary: str | None = None
        self._summary_message: dict | None = None
        self._recent_activity = ""
        self.max_tokens = _model_token_limit(model)

    def should_summarize(self, messages: list[dict]) -> bool:
        """Return whether message count and token use cross source thresholds."""
        non_system = [
            message for message in messages if message.get("role") != "system"
        ]
        if len(non_system) <= KEEP_RECENT_MESSAGES:
            return False
        tokens = _message_token_count(self.model, messages)
        return tokens > self.max_tokens * TRIGGER_FRACTION

    async def summarize(self, messages: list[dict], complete: Complete) -> list[dict]:
        """Summarize older activity through the injected completion callback."""
        system_messages = [
            message for message in messages if message.get("role") == "system"
        ]
        non_system = [
            message for message in messages if message.get("role") != "system"
        ]
        if len(non_system) <= KEEP_RECENT_MESSAGES:
            return messages

        cut_index = _safe_cut_index(non_system, KEEP_RECENT_MESSAGES)
        if cut_index == 0:
            return messages
        to_summarize = non_system[:cut_index]
        recent = non_system[cut_index:]
        if to_summarize[0] == self._summary_message:
            formatted = "\n\n".join(
                [self._recent_activity, _format_messages(to_summarize[1:])]
            )
        else:
            formatted = _format_messages(to_summarize)
        if self.running_summary:
            conversation = (
                f"## Previous Summary:\n{self.running_summary}\n\n"
                f"## New Activity:\n{formatted}"
            )
        else:
            conversation = formatted

        summary = await complete(SUMMARY_PROMPT.format(conversation=conversation))
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Summarization returned empty content")
        output = _summary_output(system_messages, recent, summary)
        self.running_summary = summary
        self._summary_message = deepcopy(output[-1])
        self._recent_activity = _format_messages(recent)
        return output


def _estimate_text_tokens(model: str, text: str) -> int:
    try:
        return token_counter(model=model, text=text)
    except Exception:
        return len(text) // 4


def _limit_text(text: str, model: str) -> str:
    if len(text) > ABSOLUTE_MAX_CHARS * 2:
        return (
            f"Error: Tool returned extremely large output ({len(text):,} characters). "
            "This exceeds the maximum allowed size. "
            "Try a more specific query or break down the request."
        )

    tokens = _estimate_text_tokens(model, text)
    if tokens <= MAX_RESULT_TOKENS or len(text) <= HEAD_CHARS + TAIL_CHARS:
        return text

    head = text[:HEAD_CHARS]
    tail = text[-TAIL_CHARS:]
    omitted = len(text) - HEAD_CHARS - TAIL_CHARS
    processed = (
        f"{head}\n\n"
        f"[... {omitted:,} characters omitted. "
        "Use more specific queries to access full data. ...]\n\n"
        f"{tail}"
    )
    if len(processed) > ABSOLUTE_MAX_CHARS:
        return (
            "Error: Tool output too large even after truncation. "
            f"Original: {len(text):,} chars. Try a more specific query."
        )
    return processed


def limit_tool_result(message: dict, model: str) -> dict:
    """Return a copied tool result with source head-tail limits applied."""
    result = deepcopy(message)
    content = result.get("content")
    if isinstance(content, str):
        result["content"] = _limit_text(content, model)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text", "")
            if isinstance(text, str):
                block["text"] = _limit_text(text, model)
    return result


__all__ = ["ReSumContext", "SUMMARY_PROMPT", "limit_tool_result"]
