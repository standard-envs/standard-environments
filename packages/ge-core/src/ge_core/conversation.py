"""Conversation adapter registry and Codex App Server transport."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from typing import Any

from ge_core.agy_conversation import AgyConversation
from ge_core.claude_conversation import ClaudeConversation
from ge_core.conversation_harness import (
    ConversationFactory,
    ToolHandler,
)


class CodexConversation:
    """A persistent App Server process with request correlation and tool dispatch."""

    def __init__(
        self,
        argv: Sequence[str],
        tool_handler: ToolHandler,
        *,
        cwd: str,
        env: dict[str, str] | None = None,
    ) -> None:
        """Keep process configuration separate from model and conversation state."""
        self.argv, self.cwd, self.env = list(argv), cwd, env
        self.tool_handler = tool_handler
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.stderr: asyncio.Task[None] | None = None
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sequence = 0
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.turn_ready = asyncio.Event()
        self._starting_turn = False
        self._interrupt_requested = False
        self._completed_turns: set[str] = set()
        self.usage: dict[str, Any] = {}
        self.tool_tasks: set[asyncio.Task[None]] = set()

    async def _write(self, message: dict[str, Any]) -> None:
        """Write one complete JSON-RPC message to the process's stdin."""
        if self.process is None or self.process.stdin is None:
            raise RuntimeError("Codex App Server is not running")
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        """Correlate replies; a transport timeout never silently resubmits a turn."""
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self._write({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, 120)
        finally:
            self.pending.pop(request_id, None)

    async def _drain_stderr(self) -> None:
        """Drain diagnostics without placing potentially sensitive native
        text in logs."""
        assert self.process is not None and self.process.stderr is not None
        while await self.process.stderr.read(65536):
            pass

    async def _serve_tool(self, event: dict[str, Any]) -> None:
        """Return only declared GE tool results; native approval requests are denied."""
        params = event.get("params", {})
        if event.get("method") != "item/tool/call":
            await self._write({"id": event["id"], "result": {"decision": "decline"}})
            return
        try:
            result = await self.tool_handler(
                params["tool"], params.get("arguments", {})
            )
            response = {
                "success": True,
                "contentItems": [{"type": "inputText", "text": json.dumps(result)}],
            }
        except Exception as exc:
            response = {
                "success": False,
                "contentItems": [{"type": "inputText", "text": str(exc)}],
            }
        await self._write({"id": event["id"], "result": response})

    def _tool_finished(self, task: asyncio.Task[None]) -> None:
        """Observe detached reply failures without exposing sensitive exception text."""
        self.tool_tasks.discard(task)
        if task.cancelled():
            return
        if (error := task.exception()) is not None:
            self.events.put_nowait(
                {
                    "method": "transport/error",
                    "params": {"message": type(error).__name__},
                }
            )

    async def _read(self) -> None:
        """Separate replies, server tool requests and ordered notifications."""
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                event = json.loads(line)
                if "method" in event:
                    if "id" in event:
                        task = asyncio.create_task(self._serve_tool(event))
                        self.tool_tasks.add(task)
                        task.add_done_callback(self._tool_finished)
                    else:
                        if event["method"] == "turn/completed":
                            values = event.get("params", {})
                            finished = values.get("turn", {}).get("id") or values.get(
                                "turnId"
                            )
                            if finished and values.get("threadId") in (
                                None,
                                self.thread_id,
                            ):
                                self._completed_turns.add(finished)
                        await self.events.put(event)
                elif (
                    future := self.pending.get(event.get("id"))
                ) is not None and not future.done():
                    if "error" in event:
                        future.set_exception(RuntimeError(json.dumps(event["error"])))
                    else:
                        future.set_result(event.get("result", {}))
        except Exception as exc:
            await self.events.put(
                {"method": "transport/error", "params": {"message": type(exc).__name__}}
            )
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Codex App Server disconnected"))
            await self.events.put({"method": "transport/closed", "params": {}})

    async def open(
        self,
        *,
        thread_id: str | None,
        model: str,
        instructions: str,
        tools: list[dict[str, Any]],
        effort: str | None = None,
    ) -> str:
        """Initialize App Server, then create or restore its durable native thread."""
        self.process = await asyncio.create_subprocess_exec(
            *self.argv,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        self.stderr = asyncio.create_task(self._drain_stderr())
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "ge-task-qa", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self._write({"method": "initialized"})
        params: dict[str, Any] = {
            "model": model,
            "cwd": self.cwd,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "developerInstructions": instructions,
        }
        if thread_id:
            params["threadId"] = thread_id
            from pathlib import Path

            rollouts = list(
                Path(self.cwd).glob(f".codex/sessions/**/*{thread_id}.jsonl")
            )
            if len(rollouts) == 1:
                params["path"] = str(rollouts[0])
            result = await self.request("thread/resume", params)
        else:
            params["dynamicTools"] = tools
            result = await self.request("thread/start", params)
        self.thread_id = result["thread"]["id"]
        return self.thread_id

    async def turn(
        self, message: str, *, effort: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Translate native notifications into the small GE conversation event set."""
        params: dict[str, Any] = {
            "threadId": self.thread_id,
            "input": [{"type": "text", "text": message}],
        }
        if effort:
            params["effort"] = effort
        self._starting_turn = True
        self._interrupt_requested = False
        self._completed_turns.clear()
        try:
            result = await self.request("turn/start", params)
            self.turn_id = result["turn"]["id"]
            self._starting_turn = False
            if self._interrupt_requested:
                self._interrupt_requested = False
                await self.interrupt()
            self.turn_ready.set()
            usage: dict[str, Any] = {}
            previous = dict(self.usage)
            message_id: str | None = None
            while True:
                event = await self.events.get()
                method, values = event["method"], event.get("params", {})
                if method.startswith("transport/"):
                    raise RuntimeError("Codex App Server disconnected during a turn")
                if values.get("threadId") not in (None, self.thread_id):
                    continue
                if values.get("turnId") not in (None, self.turn_id):
                    continue
                if method == "item/agentMessage/delta":
                    current_id = values.get("itemId")
                    if message_id is not None and current_id != message_id:
                        yield {"kind": "text", "payload": {"text": "\n\n"}}
                    message_id = current_id
                    yield {"kind": "text", "payload": {"text": values.get("delta", "")}}
                elif method in ("item/started", "item/completed"):
                    item = values.get("item", {})
                    if item.get("type") not in (
                        "agentMessage",
                        "userMessage",
                        "reasoning",
                    ):
                        yield {
                            "kind": "activity",
                            "payload": {
                                "status": method.split("/")[-1],
                                "type": item.get("type"),
                                "id": item.get("id"),
                            },
                        }
                elif method == "thread/tokenUsage/updated":
                    self.usage = values.get("tokenUsage", {}).get("total", {})
                    usage = {
                        key: max(0, value - previous.get(key, 0))
                        for key, value in self.usage.items()
                        if isinstance(value, int)
                    }
                elif method == "turn/completed":
                    status = values.get("turn", {}).get("status", "failed")
                    kind = (
                        status if status in ("completed", "interrupted") else "failed"
                    )
                    yield {
                        "kind": kind,
                        "payload": {
                            "usage": usage,
                            "error": values.get("turn", {}).get("error"),
                        },
                    }
                    return
        finally:
            self.turn_ready.clear()
            self.turn_id = None
            self._starting_turn = False
            self._interrupt_requested = False
            self._completed_turns.clear()

    async def interrupt(self) -> None:
        """Ask Codex to stop the active turn without killing its session."""
        if self._starting_turn:
            self._interrupt_requested = True
        elif self.turn_id and self.turn_id not in self._completed_turns:
            await self.request(
                "turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id}
            )

    async def close(self) -> None:
        """Stop outstanding tools and drain the child before releasing its HOME."""
        for task in self.tool_tasks:
            task.cancel()
        if self.tool_tasks:
            await asyncio.gather(*self.tool_tasks, return_exceptions=True)
        if self.process is not None and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        for reader in (self.reader, self.stderr):
            if reader is not None:
                reader.cancel()
                with suppress(asyncio.CancelledError):
                    await reader


CONVERSATION_HARNESSES: dict[str, ConversationFactory] = {
    "codex": CodexConversation,
    "claude-code": ClaudeConversation,
    "agy": AgyConversation,
}


def conversation_clis() -> tuple[str, ...]:
    """Offer only installed protocol adapters with native trace conversion."""
    from ge_core.pinned_clis import pinned_cli, plugin_harnesses

    return tuple(
        harness
        for harness in plugin_harnesses()
        if (row := pinned_cli(harness)) is not None
        and row.name in CONVERSATION_HARNESSES
        and row.run is not None
        and row.run.session_argv
        and row.run.harbor_agent
        and row.run.traces
    )
