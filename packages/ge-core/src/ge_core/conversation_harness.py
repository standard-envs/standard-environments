"""The native conversation contract shared by plugin adapters."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, Protocol

ToolHandler = Callable[[str, dict[str, Any]], Awaitable[Any]]


class ConversationHarness(Protocol):
    """The session operations a conversational plugin requires from its harness."""

    usage: dict[str, Any]
    thread_id: str | None
    #: Set after native start acceptance; clear before another turn can begin.
    turn_ready: asyncio.Event

    async def open(
        self,
        *,
        thread_id: str | None,
        model: str,
        instructions: str,
        tools: list[dict[str, Any]],
        effort: str | None = None,
    ) -> str:
        """Start or resume a native conversation with the declared tools."""
        ...

    def turn(
        self, message: str, *, effort: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield live text, tool activity, usage and a terminal turn event."""
        ...

    async def interrupt(self) -> None:
        """Interrupt the current generation without discarding the thread."""
        ...

    async def close(self) -> None:
        """Stop the process after the caller has retained its checkpoint."""
        ...


class ConversationFactory(Protocol):
    """Construct a transport adapter without leaking its wire protocol."""

    def __call__(
        self,
        argv: Sequence[str],
        tool_handler: ToolHandler,
        *,
        cwd: str,
        env: dict[str, str] | None = None,
    ) -> ConversationHarness:
        """Bind the adapter to its isolated process and authorized broker."""
        ...
