"""Claude Code's streaming control protocol behind the plugin conversation boundary."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from ge_core.claude_result import claude_result_text
from ge_core.claude_usage import claude_usage
from ge_core.conversation_harness import ToolHandler


class ClaudeConversation:
    """Keep Claude's native session and SDK MCP transport inside one adapter."""

    def __init__(
        self,
        argv: Sequence[str],
        tool_handler: ToolHandler,
        *,
        cwd: str,
        env: dict[str, str] | None = None,
    ) -> None:
        """Retain the isolated command and the trusted caller's tool handler."""
        self.argv, self.cwd, self.env = list(argv), cwd, env
        self.tool_handler = tool_handler
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.stderr: asyncio.Task[None] | None = None
        self.pending: dict[str, asyncio.Future[Any]] = {}
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.thread_id: str | None = None
        self.usage: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}
        self.interrupted = False
        self.active = False
        self.effort: str | None = None
        self.tool_tasks: dict[str, asyncio.Task[None]] = {}

    async def _write(self, value: dict[str, Any]) -> None:
        """Write one control or user message without exposing it to diagnostics."""
        if self.process is None or self.process.stdin is None:
            raise RuntimeError("Claude Code is not running")
        self.process.stdin.write((json.dumps(value) + "\n").encode())
        await self.process.stdin.drain()

    async def _request(self, subtype: str, **values: Any) -> Any:
        """Correlate a bounded control request with its success or error response."""
        request_id = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self._write(
                {
                    "type": "control_request",
                    "request_id": request_id,
                    "request": {"subtype": subtype, **values},
                }
            )
            return await asyncio.wait_for(future, 120)
        finally:
            self.pending.pop(request_id, None)

    async def _mcp(self, request: dict[str, Any]) -> dict[str, Any]:
        """Serve only the declared SDK MCP server and tools, without an HTTP port."""
        if request.get("server_name") != "ge":
            raise ValueError("Unknown MCP server")
        message = request["message"]
        method, params = message.get("method"), message.get("params", {})
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ge", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": list(self.tools.values())}
        elif (
            method == "tools/call" and params.get("name") in self.tools and self.active
        ):
            value = await self.tool_handler(params["name"], params.get("arguments", {}))
            result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        elif method in ("notifications/initialized", "ping"):
            result = {}
        else:
            raise ValueError("Unknown or inactive MCP tool request")
        return {
            "jsonrpc": "2.0",
            **({"id": message["id"]} if "id" in message else {}),
            "result": result,
        }

    async def _control(self, event: dict[str, Any]) -> None:
        """Deny native permissions and answer only the registered broker tools."""
        response: dict[str, Any] = {
            "request_id": event["request_id"],
            "subtype": "success",
        }
        try:
            request = event["request"]
            if request.get("subtype") == "mcp_message":
                response["response"] = {"mcp_response": await self._mcp(request)}
            elif request.get("subtype") == "can_use_tool":
                response["response"] = {
                    "behavior": "deny",
                    "message": "Only GE tools are enabled",
                }
            else:
                raise ValueError("Unsupported Claude control request")
        except Exception as exc:
            response.update(subtype="error", error=type(exc).__name__)
        await self._write({"type": "control_response", "response": response})

    def _finished(self, task: asyncio.Task[None]) -> None:
        """Observe detached transport errors without retaining sensitive messages."""
        for request_id, pending in list(self.tool_tasks.items()):
            if pending is task:
                del self.tool_tasks[request_id]
        if not task.cancelled() and task.exception() is not None:
            self.events.put_nowait({"type": "transport_error"})

    async def _read(self) -> None:
        """Route replies separately so interruption cannot wait behind a tool."""
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                event = json.loads(line)
                if event.get("type") == "control_response":
                    response = event["response"]
                    future = self.pending.get(response.get("request_id"))
                    if future is not None and not future.done():
                        if response.get("subtype") == "error":
                            future.set_exception(
                                RuntimeError("Claude control request failed")
                            )
                        else:
                            future.set_result(response.get("response", {}))
                elif event.get("type") == "control_request":
                    if len(self.tool_tasks) >= 8:
                        await self._write(
                            {
                                "type": "control_response",
                                "response": {
                                    "subtype": "error",
                                    "request_id": event["request_id"],
                                    "error": "Too many concurrent tool requests",
                                },
                            }
                        )
                    else:
                        task = asyncio.create_task(self._control(event))
                        self.tool_tasks[event["request_id"]] = task
                        task.add_done_callback(self._finished)
                elif event.get("type") == "control_cancel_request":
                    if cancelled := self.tool_tasks.get(event.get("request_id")):
                        cancelled.cancel()
                else:
                    await self.events.put(event)
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Claude Code disconnected"))
            await self.events.put({"type": "transport_error"})

    async def _drain_stderr(self) -> None:
        """Drain native diagnostics without publishing credential-bearing content."""
        assert self.process is not None and self.process.stderr is not None
        while await self.process.stderr.read(65536):
            pass

    def _restore(self, thread_id: str) -> None:
        """Move retained native transcripts to Claude's project path for this HOME."""
        root = Path(self.cwd) / ".claude/projects"
        sessions = list(root.glob(f"*/{thread_id}.jsonl"))
        if len(sessions) != 1:
            raise ValueError("Claude session checkpoint is missing or ambiguous")
        destination = root / re.sub(r"[^A-Za-z0-9-]", "-", self.cwd)
        if sessions[0].parent != destination:
            shutil.copytree(sessions[0].parent, destination, dirs_exist_ok=True)
            shutil.rmtree(sessions[0].parent)

    async def _resume(self, thread_id: str) -> None:
        """Move transcript files off the loop and finish before HOME can be removed."""
        restoring = asyncio.create_task(asyncio.to_thread(self._restore, thread_id))
        try:
            await asyncio.shield(restoring)
        finally:
            while not restoring.done():
                try:
                    await asyncio.shield(restoring)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not restoring.cancelled():
                restoring.exception()

    async def open(
        self,
        *,
        thread_id: str | None,
        model: str,
        instructions: str,
        tools: list[dict[str, Any]],
        effort: str | None = None,
    ) -> str:
        """Start or resume the pinned CLI with only the in-process GE MCP server."""
        self.thread_id, self.effort = thread_id or str(uuid4()), effort
        if thread_id:
            await self._resume(thread_id)
        self.tools = {
            tool["name"]: {
                key: tool[key] for key in ("name", "description", "inputSchema")
            }
            for tool in tools
        }
        argv = [
            *self.argv,
            "--model",
            model,
            "--system-prompt",
            instructions,
            "--mcp-config",
            json.dumps({"mcpServers": {"ge": {"type": "sdk", "name": "ge"}}}),
            "--allowedTools",
            ",".join(f"mcp__ge__{name}" for name in self.tools),
            "--resume" if thread_id else "--session-id",
            self.thread_id,
        ]
        if effort:
            argv += ["--effort", effort]
        self.process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        self.stderr = asyncio.create_task(self._drain_stderr())
        await self._request("initialize", hooks=None)
        return self.thread_id

    async def turn(
        self, message: str, *, effort: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Normalize streamed text and per-turn token usage without double-counting."""
        if effort != self.effort:
            raise ValueError("Claude effort is frozen for this session")
        self.interrupted, self.active = False, True
        has_text, new_text_block = False, False
        tool_names: dict[str, str] = {}
        await self._write(
            {
                "type": "user",
                "session_id": self.thread_id,
                "message": {"role": "user", "content": message},
                "parent_tool_use_id": None,
            }
        )
        try:
            while True:
                event = await self.events.get()
                if event.get("type") == "transport_error":
                    raise RuntimeError("Claude Code disconnected during a turn")
                if event.get("type") == "stream_event":
                    value = event.get("event", {})
                    if value.get("type") == "content_block_start":
                        new_text_block = (
                            value.get("content_block", {}).get("type") == "text"
                        )
                    delta = value.get("delta", {})
                    if delta.get("type") == "text_delta":
                        if new_text_block and has_text:
                            yield {"kind": "text", "payload": {"text": "\n\n"}}
                        has_text, new_text_block = True, False
                        yield {"kind": "text", "payload": {"text": delta["text"]}}
                elif event.get("type") == "assistant":
                    for block in event.get("message", {}).get("content", []):
                        if block.get("type") == "tool_use":
                            tool_names[block["id"]] = block["name"]
                            yield {
                                "kind": "activity",
                                "payload": {
                                    "status": "started",
                                    "type": block.get("name"),
                                    "id": block.get("id"),
                                },
                            }
                elif event.get("type") == "user":
                    content = event.get("message", {}).get("content", [])
                    for block in content if isinstance(content, list) else []:
                        if block.get("type") == "tool_result":
                            tool_id = block.get("tool_use_id")
                            name = tool_names.pop(tool_id, None)
                            if name is not None:
                                yield {
                                    "kind": "activity",
                                    "payload": {
                                        "status": "completed",
                                        "type": name,
                                        "id": tool_id,
                                    },
                                }
                elif event.get("type") == "result":
                    usage = claude_usage(event.get("usage", {}))
                    for key, value in usage.items():
                        self.usage[key] = self.usage.get(key, 0) + value
                    kind = (
                        "interrupted"
                        if self.interrupted
                        else "failed"
                        if event.get("is_error")
                        else "completed"
                    )
                    error = claude_result_text(event)
                    yield {
                        "kind": kind,
                        "payload": {
                            "usage": usage,
                            "error": error if event.get("is_error") else None,
                        },
                    }
                    return
        finally:
            self.active = False
            await self._cancel_tools()

    async def interrupt(self) -> None:
        """Stop the current turn while leaving the native session reusable."""
        if self.active:
            self.interrupted, self.active = True, False
            await self._cancel_tools()
            await self._request("interrupt")

    async def _cancel_tools(self) -> None:
        """Prevent pending broker replies from leaking into the next turn."""
        tasks = list(self.tool_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        """Drain cancelled tool handlers and stop all subprocess readers."""
        await self._cancel_tools()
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
        await asyncio.gather(
            *(task for task in (self.reader, self.stderr) if task is not None),
            return_exceptions=True,
        )
