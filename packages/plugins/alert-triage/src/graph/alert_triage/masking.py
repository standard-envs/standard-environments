"""Masks every tool result where it enters an agent, so no tool, MCP server or shell is left out."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT, SubAgent
from langchain.agents.middleware import AgentMiddleware
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from .redact import redact, redact_json


def _masked_message(message: Any) -> Any:
    """Return a tool message with its content masked; any other message passes as it is."""
    if not isinstance(message, ToolMessage):
        return message
    content = message.content
    masked = redact(content) if isinstance(content, str) else redact_json(content)
    return message.model_copy(update={"content": masked})


def _masked(result: ToolMessage | Command[Any]) -> ToolMessage | Command[Any]:
    """Mask a tool's result, including the messages a command (the subagent's answer) carries."""
    if isinstance(result, Command) and isinstance(result.update, dict):
        messages = result.update.get("messages")
        if messages:
            update = {**result.update, "messages": [_masked_message(m) for m in messages]}
            return Command(graph=result.graph, update=update, resume=result.resume, goto=result.goto)
        return result
    return _masked_message(result)


class MaskToolResults(AgentMiddleware[Any, Any]):
    """Runs every tool result through `redact` before the model sees it."""

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Mask a synchronous tool call's result."""
        return _masked(handler(request))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Mask an asynchronous tool call's result."""
        return _masked(await handler(request))


def masked_subagents() -> list[SubAgent]:
    """Return the default general-purpose subagent, with the agent's tools and the same masking."""
    return [{**GENERAL_PURPOSE_SUBAGENT, "middleware": [MaskToolResults()]}]
