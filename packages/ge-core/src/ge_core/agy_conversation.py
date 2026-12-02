"""Antigravity's native persistent stream with a GE-only stdio MCP broker."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import stat
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from ge_core.agy_checkpoint import restore_database
from ge_core.agy_usage import agy_counters, agy_usage
from ge_core.conversation_harness import ToolHandler
from ge_core.native_trace import event_lines
from ge_core.pinned_clis import open_plain_file
from ge_core.thread_work import shielded_thread

MAX_MESSAGE = 4 * 1024 * 1024


def _append_trace(path: Path, line: bytes) -> None:
    """Persist one native event before it reaches the active turn."""
    with path.open("a") as output:
        output.write(line.decode())
        output.flush()


class AgyConversation:
    """Keep native execution isolated while only declared active tools reach GE."""

    def __init__(
        self,
        argv: Sequence[str],
        tool_handler: ToolHandler,
        *,
        cwd: str,
        env: dict[str, str] | None = None,
    ) -> None:
        """Retain process configuration separately from turn authorization."""
        self.argv, self.cwd, self.env = list(argv), cwd, env
        self.tool_handler = tool_handler
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.stderr: asyncio.Task[None] | None = None
        self.broker: asyncio.Task[None] | None = None
        self.tools: dict[str, dict[str, Any]] = {}
        self.tool_tasks: set[asyncio.Task[None]] = set()
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.thread_id: str | None = None
        self.usage: dict[str, Any] = {}
        self.native_usage: dict[str, int] = {}
        self.active = False
        self.turn_ready = asyncio.Event()
        self.interrupted = False
        self.effort: str | None = None
        self.epoch: str | None = None
        self.mailbox = Path(cwd) / (".ge-mcp-" + uuid4().hex)

    async def _mcp(self, message: dict[str, Any]) -> dict[str, Any]:
        """Serve protocol setup and only the declared tools during an active turn."""
        method, params = message.get("method"), message.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("Invalid MCP parameters")
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ge", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": list(self.tools.values())}
        elif (
            method == "tools/call" and self.active and params.get("name") in self.tools
        ):
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("Invalid GE tool arguments")
            value = await self.tool_handler(params["name"], arguments)
            result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        elif method in ("notifications/initialized", "ping"):
            result = {}
        else:
            raise ValueError("Unknown or inactive GE MCP request")
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}

    async def _serve(self, path: Path) -> None:
        """Read one link-free request and publish its bounded, correlated response."""
        message: dict[str, Any] = {}
        try:
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags)) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MESSAGE:
                    raise ValueError("Invalid MCP request file")
                decoded = json.loads(stream.read(MAX_MESSAGE + 1))
                if not isinstance(decoded, dict):
                    raise ValueError("Invalid MCP message")
                message = decoded
            if message.get("method") == "tools/call" and (
                not self.epoch or message.pop("_ge_epoch", None) != self.epoch
            ):
                raise ValueError("Stale MCP tool request")
            response = await asyncio.wait_for(self._mcp(message), 120)
        except (Exception, asyncio.CancelledError) as exc:
            response = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32603, "message": type(exc).__name__},
            }
        finally:
            path.unlink(missing_ok=True)
        encoded = json.dumps(response)
        if len(encoded.encode()) > MAX_MESSAGE:
            encoded = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {
                        "code": -32603,
                        "message": "GE tool response exceeds its limit",
                    },
                }
            )
        temporary = path.with_suffix(".partial")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(temporary, flags, 0o600), "w") as output:
            output.write(encoded)
        temporary.replace(path.with_suffix(".response"))

    def _finished(self, task: asyncio.Task[None]) -> None:
        """Observe broker failures before the next turn reuses this session."""
        self.tool_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.events.put_nowait({"event": "transport_error"})

    async def _broker(self) -> None:
        """Keep tool requests cancellable without opening an HTTP or host socket."""
        pending: set[Path] = set()
        try:
            while True:
                for path in self.mailbox.glob("*.request"):
                    if path in pending or len(self.tool_tasks) >= 8:
                        continue
                    if not re.fullmatch(r"[0-9a-f]{32}\.request", path.name):
                        raise ValueError("Invalid MCP request name")
                    pending.add(path)
                    task = asyncio.create_task(self._serve(path))
                    self.tool_tasks.add(task)
                    task.add_done_callback(self._finished)

                    def release(_: asyncio.Task[None], path: Path = path) -> None:
                        """Release this request path once its serving task finishes."""
                        pending.discard(path)

                    task.add_done_callback(release)
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.events.put({"event": "transport_error"})

    async def _read(self) -> None:
        """Retain native stream usage and forward ordered events to the active turn."""
        assert self.process is not None and self.process.stdout is not None
        stream = Path(self.cwd) / ".gemini/antigravity-cli/stream.jsonl"
        try:
            while line := await self.process.stdout.readline():
                event = json.loads(line)
                if (
                    isinstance(event, dict)
                    and event.get("event") == "result"
                    and isinstance(event.get("result"), dict)
                    and event.get("conversation_id") in (None, self.thread_id)
                ):
                    self.active = False
                await shielded_thread(_append_trace, stream, line)
                if isinstance(event, dict):
                    await self.events.put(event)
        finally:
            await self.events.put({"event": "transport_error"})

    async def _drain_stderr(self) -> None:
        """Discard native diagnostics so credential-bearing errors cannot escape."""
        assert self.process is not None and self.process.stderr is not None
        while await self.process.stderr.read(65536):
            pass

    def _configure(self, instructions: str) -> None:
        """Install one empty-tool primary agent and the private stdio MCP relay."""
        home = Path(self.cwd)
        config = home / ".gemini/config"
        agents = config / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        (agents / "ge-task-qa.md").write_text(
            "---\nname: ge-task-qa\ndescription: GE Task QA\ntools: []\n"
            "mainAgent: true\nsubagent: false\nenable_mcp_tools: true\n---\n"
            + instructions
        )
        self.mailbox.mkdir(mode=0o700)
        (self.mailbox / "epoch").write_text("")
        bridge = self.mailbox / "bridge.py"
        shutil.copyfile(Path(__file__).with_name("agy_mcp_bridge.py"), bridge)
        (config / "mcp_config.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "ge": {
                            "command": "python3",
                            "args": [str(bridge), str(self.mailbox)],
                        }
                    }
                }
            )
        )
        (config / "hooks.json").write_text(
            json.dumps(
                {
                    "ge-tool-policy": {
                        "PreToolUse": [
                            {
                                "matcher": "*",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": shlex.join(
                                            [
                                                "python3",
                                                str(bridge),
                                                "--guard",
                                                json.dumps(list(self.tools)),
                                            ]
                                        ),
                                    }
                                ],
                            }
                        ],
                    }
                }
            )
        )
        runtime = home / ".gemini/antigravity-cli"
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "settings.json").write_text(
            json.dumps(
                {
                    "permissions": {
                        "allow": [f"mcp(ge/{name})" for name in self.tools],
                    }
                }
            )
        )
        conversations = runtime / "conversations"
        for path in conversations.glob("*.db"):
            checkpoint = open_plain_file(conversations, path)
            if checkpoint is None:
                continue
            with checkpoint:
                native = checkpoint.read(16) == b"SQLite format 3\x00"
            if not native:
                restore_database(path)
        stream = runtime / "stream.jsonl"
        if stream.is_file():
            for line in event_lines(stream):
                try:
                    event = json.loads(line)
                    if (
                        isinstance(event, dict)
                        and event.get("event") == "result"
                        and isinstance(event.get("result"), dict)
                    ):
                        self.native_usage.update(
                            agy_counters(event["result"].get("usage"))
                        )
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue

    async def open(
        self,
        *,
        thread_id: str | None,
        model: str,
        instructions: str,
        tools: list[dict[str, Any]],
        effort: str | None = None,
    ) -> str:
        """Create or resume a native conversation under the restricted GE agent."""
        if thread_id:
            state = (
                Path(self.cwd)
                / ".gemini/antigravity-cli/conversations"
                / f"{thread_id}.db"
            )
            stream = (
                open_plain_file(Path(self.cwd), state)
                if re.fullmatch(r"[A-Za-z0-9-]+", thread_id)
                else None
            )
            if stream is None:
                raise ValueError("Antigravity conversation checkpoint is missing")
            stream.close()
        self.tools = {
            tool["name"]: {
                key: tool[key]
                for key in (
                    "name",
                    "description",
                    "inputSchema",
                )
            }
            for tool in tools
        }
        self.thread_id, self.effort = thread_id, effort
        await shielded_thread(self._configure, instructions)
        argv = [*self.argv, "--agent", "ge-task-qa", "--model", model]
        if thread_id:
            argv += ["--conversation", thread_id]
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
        self.broker = asyncio.create_task(self._broker())
        event = await asyncio.wait_for(self.events.get(), 120)
        if event.get("event") != "init" or not event.get("conversation_id"):
            raise RuntimeError("Antigravity did not initialize its conversation")
        if thread_id and event["conversation_id"] != thread_id:
            await self.close()
            raise ValueError("Antigravity resumed conversation identity changed")
        self.thread_id = event["conversation_id"]
        return self.thread_id

    async def turn(
        self, message: str, *, effort: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Normalize live deltas, activity and cumulative usage into per-turn events."""
        if effort != self.effort:
            raise ValueError("Antigravity effort is frozen for this session")
        if self.process is None or self.process.stdin is None:
            raise RuntimeError("Antigravity is not running")
        self.active, self.interrupted = True, False
        self.epoch = uuid4().hex
        epoch = self.mailbox / "epoch.partial"
        epoch.write_text(self.epoch)
        epoch.replace(self.mailbox / "epoch")
        self.process.stdin.write(
            (
                json.dumps({"event": "user", "message": {"content": message}}) + "\n"
            ).encode()
        )
        await self.process.stdin.drain()
        self.turn_ready.set()
        text_step: int | None = None
        has_text = False
        try:
            while True:
                event = await self.events.get()
                if not isinstance(event, dict):
                    continue
                kind = event.get("event")
                if kind == "transport_error":
                    raise RuntimeError("Antigravity disconnected during a turn")
                if kind == "step_update":
                    step = event.get("step_update")
                    if not isinstance(step, dict):
                        continue
                    if step.get("step_type") == "agent_response" and step.get(
                        "text_delta"
                    ):
                        if has_text and text_step != step.get("step_index"):
                            yield {"kind": "text", "payload": {"text": "\n\n"}}
                        has_text, text_step = True, step.get("step_index")
                        yield {"kind": "text", "payload": {"text": step["text_delta"]}}
                    elif step.get("step_type") == "tool":
                        yield {
                            "kind": "activity",
                            "payload": {
                                "status": "started"
                                if step.get("state") == "ACTIVE"
                                else "completed",
                                "type": step.get("tool_name"),
                                "id": str(step.get("step_index")),
                            },
                        }
                elif kind == "result":
                    result = event.get("result")
                    if not isinstance(result, dict):
                        continue
                    previous = agy_usage(self.native_usage)
                    counters = agy_counters(result.get("usage"))
                    self.native_usage.update(counters)
                    usage = (
                        {
                            key: max(0, value - previous.get(key, 0))
                            for key, value in agy_usage(self.native_usage).items()
                        }
                        if counters
                        else {}
                    )
                    for key, value in usage.items():
                        self.usage[key] = self.usage.get(key, 0) + value
                    status = result.get("status")
                    terminal = (
                        "interrupted"
                        if self.interrupted or status in ("INTERRUPTED", "CANCELED")
                        else "completed"
                        if status == "SUCCESS"
                        else "failed"
                    )
                    yield {
                        "kind": terminal,
                        "payload": {"usage": usage, "error": result.get("error")},
                    }
                    return
        finally:
            self.turn_ready.clear()
            self.active = False
            self.epoch = None
            await self._cancel_tools()

    async def _cancel_tools(self) -> None:
        """Finish cancellation replies before another turn authorizes broker calls."""
        tasks = list(self.tool_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def interrupt(self) -> None:
        """Use native SIGINT cancellation instead of unsupported control messages."""
        if self.active and self.process is not None:
            self.active, self.interrupted = False, True
            self.epoch = None
            await self._cancel_tools()
            self.process.send_signal(signal.SIGINT)

    async def close(self) -> None:
        """Stop the native child and all broker work before HOME is removed."""
        self.active = False
        await self._cancel_tools()
        if self.process is not None and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        readers = [
            task for task in (self.reader, self.stderr, self.broker) if task is not None
        ]
        for task in readers:
            task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        shutil.rmtree(self.mailbox, ignore_errors=True)
