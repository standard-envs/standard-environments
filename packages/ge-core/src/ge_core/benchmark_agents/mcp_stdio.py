#!/usr/bin/env python3
"""Private stdio MCP transport helper uploaded into a Harbor task environment."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from asyncio.exceptions import TimeoutError as AsyncioTimeoutError  # noqa: UP041
from pathlib import Path
from typing import Any

MAX_RESPONSE = 8 * 1024 * 1024
MAX_REQUEST = 64 * 1024
MAX_TOOLS = 4096
SUPPORTED_VERSIONS = {
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
}
SAFE_ERRORS = {
    "helper_internal_failure",
    "helper_lifecycle_failure",
    "helper_request_too_large",
    "helper_transport_failure",
    "malformed_helper_request",
    "malformed_mcp_envelope",
    "malformed_mcp_json",
    "malformed_mcp_result",
    "malformed_pagination_cursor",
    "malformed_tool_catalog",
    "malformed_tool_input_schema",
    "mcp_eof",
    "mcp_json_rpc_failure",
    "mcp_response_too_large",
    "mcp_session_unavailable",
    "mcp_timeout",
    "mismatched_mcp_response_id",
    "repeated_pagination_cursor",
    "tool_catalog_too_large",
    "unknown_mcp_server",
    "unsupported_helper_operation",
    "unsupported_protocol_version",
}


class TransportFailure(RuntimeError):
    def __init__(self, category: str) -> None:
        if category not in SAFE_ERRORS:
            category = "helper_internal_failure"
        self.category = category
        super().__init__(category)


class ServerSession:
    def __init__(self, config: dict[str, Any], timeout: float) -> None:
        self.name = config["name"]
        self.command = config["command"]
        self.arguments = config["arguments"]
        self.timeout = timeout
        self.process: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._lock = asyncio.Lock()
        self._broken = False

    async def start(self) -> None:
        deadline = time.monotonic() + self.timeout
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.command,
                *self.arguments,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                limit=MAX_RESPONSE,
            )
            if self.process.stdin is not None:
                self.process.stdin.transport.set_write_buffer_limits(
                    high=4096, low=1024
                )
            result = await self.request(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "ge-task-tools", "version": "1"},
                },
                deadline=deadline,
            )
            version = (
                result.get("protocolVersion") if isinstance(result, dict) else None
            )
            if version not in SUPPORTED_VERSIONS:
                raise TransportFailure("unsupported_protocol_version")
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                    "params": {},
                },
                deadline,
            )
        except BaseException:
            await self.stop()
            raise

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            if self._broken:
                raise TransportFailure("mcp_session_unavailable")
            request_id = self._next_id
            self._next_id += 1
            if deadline is None:
                deadline = time.monotonic() + self.timeout
            try:
                await self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": params,
                    },
                    deadline,
                )
                return await self._read_response(request_id, deadline)
            except asyncio.CancelledError:
                self._broken = True
                await self.stop()
                raise
            except BaseException:
                self._broken = True
                await self.stop()
                raise

    async def list_tools(self) -> list[dict[str, Any]]:
        try:
            return await self._list_tools()
        except BaseException:
            self._broken = True
            await self.stop()
            raise

    async def _list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            params = {} if cursor is None else {"cursor": cursor}
            result = await self.request("tools/list", params)
            page = result.get("tools")
            if not isinstance(page, list) or not all(
                isinstance(item, dict) for item in page
            ):
                raise TransportFailure("malformed_tool_catalog")
            if any(not isinstance(item.get("name"), str) for item in page):
                raise TransportFailure("malformed_tool_catalog")
            if any(not isinstance(item.get("inputSchema"), dict) for item in page):
                raise TransportFailure("malformed_tool_input_schema")
            tools.extend(page)
            if len(tools) > MAX_TOOLS:
                raise TransportFailure("tool_catalog_too_large")
            next_cursor = result.get("nextCursor")
            if next_cursor is None:
                return tools
            if not isinstance(next_cursor, str) or not next_cursor:
                raise TransportFailure("malformed_pagination_cursor")
            if next_cursor in seen:
                raise TransportFailure("repeated_pagination_cursor")
            seen.add(next_cursor)
            cursor = next_cursor

    async def _write(self, message: dict[str, Any], deadline: float) -> None:
        process = self.process
        if process is None or process.stdin is None or process.returncode is not None:
            raise TransportFailure("mcp_eof")
        encoded = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        try:
            process.stdin.write(encoded)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AsyncioTimeoutError
            await asyncio.wait_for(process.stdin.drain(), remaining)
        except AsyncioTimeoutError as error:
            raise TransportFailure("mcp_timeout") from error
        except (BrokenPipeError, ConnectionResetError) as error:
            raise TransportFailure("mcp_eof") from error

    async def _read_response(self, request_id: int, deadline: float) -> dict[str, Any]:
        process = self.process
        if process is None or process.stdout is None:
            raise TransportFailure("mcp_eof")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportFailure("mcp_timeout")
            try:
                line = await asyncio.wait_for(process.stdout.readline(), remaining)
            except AsyncioTimeoutError as error:
                raise TransportFailure("mcp_timeout") from error
            except ValueError as error:
                raise TransportFailure("mcp_response_too_large") from error
            if not line:
                raise TransportFailure("mcp_eof")
            if len(line) > MAX_RESPONSE:
                raise TransportFailure("mcp_response_too_large")
            try:
                message = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise TransportFailure("malformed_mcp_json") from error
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise TransportFailure("malformed_mcp_envelope")
            if "method" in message:
                if "result" in message or "error" in message:
                    raise TransportFailure("malformed_mcp_envelope")
                if not isinstance(message["method"], str):
                    raise TransportFailure("malformed_mcp_envelope")
                params = message.get("params", {})
                if not isinstance(params, (dict, list)):
                    raise TransportFailure("malformed_mcp_envelope")
                if "id" in message and not _valid_message_id(message["id"]):
                    raise TransportFailure("malformed_mcp_envelope")
                await self._answer_server_message(message, deadline)
                continue
            if "id" not in message:
                raise TransportFailure("malformed_mcp_envelope")
            response_id = message["id"]
            if type(response_id) is not type(request_id) or response_id != request_id:
                raise TransportFailure("mismatched_mcp_response_id")
            if "params" in message:
                raise TransportFailure("malformed_mcp_envelope")
            has_result = "result" in message
            has_error = "error" in message
            if has_result == has_error:
                raise TransportFailure("malformed_mcp_envelope")
            if has_error:
                rpc_error = message["error"]
                if (
                    not isinstance(rpc_error, dict)
                    or not isinstance(rpc_error.get("code"), int)
                    or isinstance(rpc_error.get("code"), bool)
                    or not isinstance(rpc_error.get("message"), str)
                ):
                    raise TransportFailure("malformed_mcp_envelope")
                raise TransportFailure("mcp_json_rpc_failure")
            result = message["result"]
            if not isinstance(result, dict):
                raise TransportFailure("malformed_mcp_result")
            return result

    async def _answer_server_message(
        self, message: dict[str, Any], deadline: float
    ) -> None:
        if "id" not in message:
            return
        if message.get("method") == "ping":
            answer = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        else:
            answer = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32601, "message": "Method not found"},
            }
        await self._write(answer, deadline)

    async def stop(self) -> None:
        process = self.process
        if process is None:
            return
        self.process = None
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 0.5)
            return
        except AsyncioTimeoutError:
            pass
        _signal_group(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), 0.5)
            return
        except AsyncioTimeoutError:
            pass
        _signal_group(process.pid, signal.SIGKILL)
        with contextlib.suppress(AsyncioTimeoutError):
            await asyncio.wait_for(process.wait(), 0.5)


def _valid_message_id(value: Any) -> bool:
    return value is None or (
        not isinstance(value, bool) and isinstance(value, (str, int, float))
    )


class Helper:
    def __init__(self, sessions: list[ServerSession], socket_path: Path) -> None:
        self.sessions = sessions
        self.socket_path = socket_path
        self.stop_event = asyncio.Event()

    async def dispatch(self, request: dict[str, Any]) -> Any:
        operation = request.get("op")
        if operation == "list":
            catalog: list[dict[str, Any]] = []
            for session in self.sessions:
                for tool in await session.list_tools():
                    catalog.append({"server": session.name, "tool": tool})
                    if len(catalog) > MAX_TOOLS:
                        raise TransportFailure("tool_catalog_too_large")
            return catalog
        if operation == "call":
            server_name = request.get("server")
            name = request.get("name")
            arguments = request.get("arguments")
            if not isinstance(server_name, str) or not isinstance(name, str):
                raise TransportFailure("malformed_helper_request")
            if not isinstance(arguments, dict):
                raise TransportFailure("malformed_helper_request")
            target_session = next(
                (item for item in self.sessions if item.name == server_name), None
            )
            if target_session is None:
                raise TransportFailure("unknown_mcp_server")
            return await target_session.request(
                "tools/call", {"name": name, "arguments": arguments}
            )
        if operation == "close":
            await self.close_sessions()
            self.stop_event.set()
            return None
        raise TransportFailure("unsupported_helper_operation")

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            line = await reader.readline()
            if not line or len(line) > MAX_REQUEST + 1:
                raise TransportFailure("helper_request_too_large")
            try:
                request = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise TransportFailure("malformed_helper_request") from error
            if not isinstance(request, dict):
                raise TransportFailure("malformed_helper_request")
            result = await self.dispatch(request)
            response = {"ok": True, "result": result}
        except asyncio.CancelledError:
            raise
        except TransportFailure as error:
            response = {"ok": False, "error": error.category}
        except BaseException:
            response = {"ok": False, "error": "helper_internal_failure"}
        try:
            writer.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    async def close_sessions(self) -> None:
        await asyncio.gather(*(session.stop() for session in self.sessions))


def _signal_group(pid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, sig)


def _write_status(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


async def _serve(config_path: Path, socket_path: Path, status_path: Path) -> int:
    sessions: list[ServerSession] = []
    helper: Helper | None = None
    server: asyncio.AbstractServer | None = None
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        timeout = float(config["timeout_sec"])
        sessions = [ServerSession(item, timeout) for item in config["servers"]]
        await asyncio.gather(*(session.start() for session in sessions))
        helper = Helper(sessions, socket_path)
        if socket_path.exists():
            socket_path.unlink()
        server = await asyncio.start_unix_server(
            helper.handle, path=socket_path, limit=MAX_REQUEST + 2
        )
        os.chmod(socket_path, 0o600)
        _write_status(
            status_path,
            {
                "ready": True,
                "pid": os.getpid(),
                "children": [
                    session.process.pid for session in sessions if session.process
                ],
            },
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, helper.stop_event.set)
        await helper.stop_event.wait()
        return 0
    except TransportFailure as error:
        _write_status(status_path, {"ready": False, "error": error.category})
        return 1
    except BaseException:
        _write_status(
            status_path, {"ready": False, "error": "helper_lifecycle_failure"}
        )
        return 1
    finally:
        if server is not None:
            server.close()
            await server.wait_closed()
        if helper is not None:
            await helper.close_sessions()
        else:
            await asyncio.gather(*(session.stop() for session in sessions))
        if socket_path.exists():
            socket_path.unlink()


def _start(config_path: Path, socket_path: Path, status_path: Path) -> int:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    process = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "serve",
            str(config_path),
            str(socket_path),
            str(status_path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + float(config["timeout_sec"]) + 2
    while time.monotonic() < deadline:
        if status_path.exists():
            status = json.loads(status_path.read_text(encoding="utf-8"))
            if status.get("ready"):
                print(json.dumps({"ok": True, "result": None}))
                return 0
            category = status.get("error")
            if category not in SAFE_ERRORS:
                category = "helper_lifecycle_failure"
            print(json.dumps({"ok": False, "error": category}))
            process.wait(timeout=2)
            return 1
        if process.poll() is not None:
            print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
            return 1
        time.sleep(0.01)
    _signal_group(process.pid, signal.SIGTERM)
    print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
    return 1


async def _socket_request(socket_path: Path, payload: str) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(socket_path, limit=MAX_RESPONSE)
    writer.write(payload.encode() + b"\n")
    await writer.drain()
    try:
        line = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    if not line or len(line) > MAX_RESPONSE:
        raise TransportFailure("helper_transport_failure")
    try:
        response = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TransportFailure("helper_transport_failure") from error
    if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
        raise TransportFailure("helper_transport_failure")
    return response


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _terminate_status(status_path: Path) -> None:
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    pids = [pid for pid in status.get("children", []) if isinstance(pid, int)]
    pid = status.get("pid")
    if isinstance(pid, int):
        pids.append(pid)
    for owned_pid in pids:
        _signal_group(owned_pid, signal.SIGTERM)
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline and any(_is_running(item) for item in pids):
        time.sleep(0.01)
    for owned_pid in pids:
        if _is_running(owned_pid):
            _signal_group(owned_pid, signal.SIGKILL)


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="operation", required=True)
    for operation in ("start", "serve"):
        command = subparsers.add_parser(operation)
        command.add_argument("config", type=Path)
        command.add_argument("socket", type=Path)
        command.add_argument("status", type=Path)
    request = subparsers.add_parser("request")
    request.add_argument("socket", type=Path)
    request.add_argument("payload")
    close = subparsers.add_parser("close")
    close.add_argument("socket", type=Path)
    close.add_argument("status", type=Path)
    stop = subparsers.add_parser("stop")
    stop.add_argument("status", type=Path)
    args = parser.parse_args()
    if args.operation == "serve":
        return asyncio.run(_serve(args.config, args.socket, args.status))
    if args.operation == "start":
        try:
            return _start(args.config, args.socket, args.status)
        except BaseException:
            print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
            return 1
    if args.operation == "request":
        try:
            response = asyncio.run(_socket_request(args.socket, args.payload))
        except BaseException:
            response = {"ok": False, "error": "helper_transport_failure"}
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response["ok"] else 1
    if args.operation == "stop":
        try:
            _terminate_status(args.status)
            print(json.dumps({"ok": True, "result": None}))
            return 0
        except BaseException:
            print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
            return 1
    try:
        payload = json.dumps({"op": "close"}, separators=(",", ":"))
        response = asyncio.run(_socket_request(args.socket, payload))
        print(json.dumps(response, separators=(",", ":")))
        return 0 if response["ok"] else 1
    except BaseException:
        _terminate_status(args.status)
        print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
