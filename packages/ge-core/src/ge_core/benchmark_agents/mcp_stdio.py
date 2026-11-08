#!/usr/bin/env python3
"""Private stdio MCP transport helper uploaded into a Harbor task environment."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from asyncio.exceptions import TimeoutError as AsyncioTimeoutError  # noqa: UP041
from collections.abc import Callable
from pathlib import Path
from typing import Any

MAX_RESPONSE = 8 * 1024 * 1024
MAX_REQUEST = 64 * 1024
MAX_TOOLS = 4096
STOP_EXIT_WAIT_SEC = 2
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
        self.process_identity: dict[str, str] | None = None
        self._next_id = 1
        self._lock = asyncio.Lock()
        self._broken = False
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: tuple[int, float, asyncio.Future[dict[str, Any]]] | None = None
        self.on_spawn: Callable[[], None] | None = None

    async def start(self) -> None:
        deadline = time.monotonic() + self.timeout
        try:
            spawning = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    self.command,
                    *self.arguments,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                    limit=MAX_RESPONSE,
                )
            )
            try:
                self.process = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                self.process = await spawning
                self.process_identity = _process_identity(self.process.pid)
                if self.on_spawn is not None:
                    self.on_spawn()
                raise
            self.process_identity = _process_identity(self.process.pid)
            if self.on_spawn is not None:
                self.on_spawn()
            self._reader_task = asyncio.create_task(self._read_messages())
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
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        try:
            await asyncio.wait_for(
                self._lock.acquire(), max(0, deadline - time.monotonic())
            )
        except AsyncioTimeoutError as error:
            raise TransportFailure("mcp_timeout") from error
        try:
            if time.monotonic() >= deadline:
                raise TransportFailure("mcp_timeout")
            if self._broken:
                raise TransportFailure("mcp_session_unavailable")
            request_id = self._next_id
            self._next_id += 1
            response: asyncio.Future[dict[str, Any]] = (
                asyncio.get_running_loop().create_future()
            )
            self._pending = (request_id, deadline, response)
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
                try:
                    return await asyncio.wait_for(
                        response, max(0, deadline - time.monotonic())
                    )
                except AsyncioTimeoutError as error:
                    raise TransportFailure("mcp_timeout") from error
            except asyncio.CancelledError:
                self._broken = True
                await self.stop()
                raise
            except BaseException as error:
                if (
                    isinstance(error, TransportFailure)
                    and error.category == "mcp_json_rpc_failure"
                ):
                    raise
                self._broken = True
                await self.stop()
                raise
            finally:
                self._pending = None
                if response.done() and not response.cancelled():
                    response.exception()
        finally:
            self._lock.release()

    async def list_tools(
        self, *, deadline: float | None = None
    ) -> list[dict[str, Any]]:
        if deadline is None:
            deadline = time.monotonic() + self.timeout
        try:
            return await self._list_tools(deadline)
        except BaseException as error:
            if not self._broken and (
                isinstance(error, asyncio.CancelledError)
                or isinstance(error, TransportFailure)
                and error.category == "mcp_timeout"
            ):
                raise
            if (
                isinstance(error, TransportFailure)
                and error.category == "mcp_json_rpc_failure"
            ):
                raise
            self._broken = True
            await self.stop()
            raise

    async def _list_tools(self, deadline: float) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        total_bytes = 0
        pages = 0
        while True:
            params = {} if cursor is None else {"cursor": cursor}
            result = await self.request("tools/list", params, deadline=deadline)
            total_bytes += len(json.dumps(result, separators=(",", ":")).encode())
            pages += 1
            if total_bytes > MAX_RESPONSE or pages > MAX_TOOLS:
                raise TransportFailure("tool_catalog_too_large")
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
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AsyncioTimeoutError
            process.stdin.write(encoded)
            await asyncio.wait_for(process.stdin.drain(), remaining)
        except AsyncioTimeoutError as error:
            raise TransportFailure("mcp_timeout") from error
        except (BrokenPipeError, ConnectionResetError) as error:
            raise TransportFailure("mcp_eof") from error

    async def _read_messages(self) -> None:
        try:
            await self._read_messages_until_failure()
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            self._broken = True
            if self._pending is not None and not self._pending[2].done():
                self._pending[2].set_exception(error)
            await self.stop()

    async def _read_messages_until_failure(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            raise TransportFailure("mcp_eof")
        while True:
            try:
                line = await process.stdout.readline()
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
                deadline = (
                    self._pending[1]
                    if self._pending is not None
                    else time.monotonic() + self.timeout
                )
                await self._answer_server_message(message, deadline)
                continue
            if "id" not in message:
                raise TransportFailure("malformed_mcp_envelope")
            response_id = message["id"]
            if self._pending is None or self._pending[2].done():
                raise TransportFailure("mismatched_mcp_response_id")
            request_id, _, response = self._pending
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
                response.set_exception(TransportFailure("mcp_json_rpc_failure"))
                continue
            result = message["result"]
            if not isinstance(result, dict):
                raise TransportFailure("malformed_mcp_result")
            response.set_result(result)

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
            reader = self._reader_task
            if reader is not None and reader is not asyncio.current_task():
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
            return
        descriptors = _owned_session_pidfds(process.pid, self.process_identity)
        self.process = None
        try:
            reader = self._reader_task
            if reader is not None and reader is not asyncio.current_task():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
            if process.stdin is not None:
                process.stdin.close()
            with contextlib.suppress(AsyncioTimeoutError):
                await asyncio.wait_for(process.wait(), 0.5)
            for descriptor in descriptors:
                with contextlib.suppress(ProcessLookupError):
                    _pidfd_call("pidfd_send_signal", descriptor, signal.SIGTERM)
            if descriptors:
                await asyncio.sleep(0.5)
            for descriptor in descriptors:
                with contextlib.suppress(ProcessLookupError):
                    _pidfd_call("pidfd_send_signal", descriptor, signal.SIGKILL)
            with contextlib.suppress(AsyncioTimeoutError):
                await asyncio.wait_for(process.wait(), 0.5)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)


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
            total_bytes = len(b'{"ok":true,"result":[]}\n')
            deadline = time.monotonic() + min(
                (session.timeout for session in self.sessions), default=0
            )
            for session in self.sessions:
                for tool in await session.list_tools(deadline=deadline):
                    entry = {"server": session.name, "tool": tool}
                    total_bytes += len(
                        json.dumps(entry, separators=(",", ":")).encode()
                    ) + bool(catalog)
                    if total_bytes > MAX_RESPONSE:
                        raise TransportFailure("tool_catalog_too_large")
                    catalog.append(entry)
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
            try:
                line = await reader.readline()
            except ValueError as error:
                raise TransportFailure("helper_request_too_large") from error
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


def _startup_notice(descriptor: int, notice: bytes) -> bool:
    """Send one startup byte and close the private pipe even if its reader died."""
    try:
        os.write(descriptor, notice)
        return True
    except BrokenPipeError:
        return False
    finally:
        os.close(descriptor)


async def _serve(
    config_path: Path,
    socket_path: Path,
    status_path: Path,
    startup_fd: int | None = None,
) -> int:
    """Serve initialized MCP sessions and publish their recoverable ownership."""
    sessions: list[ServerSession] = []
    helper: Helper | None = None
    server: asyncio.AbstractServer | None = None
    status: dict[str, Any] = {"ready": False, "starting": True}

    def publish() -> None:
        status.update(
            pid=os.getpid(),
            children=[session.process.pid for session in sessions if session.process],
            process_identities={
                str(os.getpid()): _process_identity(os.getpid()),
                **{
                    str(session.process.pid): session.process_identity
                    for session in sessions
                    if session.process
                },
            },
        )
        _write_status(status_path, status)

    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    publish()
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        timeout = float(config["timeout_sec"])
        sessions = [ServerSession(item, timeout) for item in config["servers"]]
        for session in sessions:
            session.on_spawn = publish
        outcomes = await asyncio.gather(
            *(session.start() for session in sessions), return_exceptions=True
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        helper = Helper(sessions, socket_path)
        if socket_path.exists():
            socket_path.unlink()
        server = await asyncio.start_unix_server(
            helper.handle, path=socket_path, limit=MAX_REQUEST + 2
        )
        os.chmod(socket_path, 0o600)
        status.update(ready=True, starting=False)
        publish()
        if startup_fd is not None:
            notified = _startup_notice(startup_fd, b"R")
            startup_fd = None
            if not notified:
                raise RuntimeError("startup reader closed")
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, helper.stop_event.set)
        await helper.stop_event.wait()
        return 0
    except TransportFailure as error:
        status.update(ready=False, error=error.category)
        return 1
    except BaseException:
        status.update(ready=False, error="helper_lifecycle_failure")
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
        status.update(ready=False, starting=False, stopped=True)
        publish()
        if startup_fd is not None:
            _startup_notice(startup_fd, b"E")


def _start(config_path: Path, socket_path: Path, status_path: Path) -> int:
    """Wait for the child publication or its EOF under the startup deadline."""
    config = json.loads(config_path.read_text(encoding="utf-8"))
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "serve",
                str(config_path),
                str(socket_path),
                str(status_path),
                "--startup-fd",
                str(write_fd),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(write_fd,),
        )
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    deadline = time.monotonic() + float(config["timeout_sec"]) + 2
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as reader:
            with selectors.DefaultSelector() as selector:
                selector.register(reader, selectors.EVENT_READ)
                ready = selector.select(max(0, deadline - time.monotonic()))
            if not ready:
                _signal_group(process.pid, signal.SIGTERM)
                print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
                return 1
            notice = reader.read(1)
        status = {}
        if notice in (b"R", b"E"):
            with contextlib.suppress(OSError, ValueError):
                status = json.loads(status_path.read_text(encoding="utf-8"))
        if notice == b"R" and isinstance(status, dict) and status.get("ready") is True:
            print(json.dumps({"ok": True, "result": None}))
            return 0
        category = status.get("error") if isinstance(status, dict) else None
        if notice != b"E" or category not in SAFE_ERRORS:
            category = "helper_lifecycle_failure"
        if notice != b"E" and process.poll() is None:
            # macOS can reject a signal while the owned child is becoming a zombie.
            # The failure response leaves the identity receipt for caller cleanup.
            with contextlib.suppress(PermissionError):
                _signal_group(process.pid, signal.SIGTERM)
        # POSIX wait(timeout) polls; this short-lived command uses a blocking waiter.
        # The daemon ends with the command even if the child stays alive.
        waiter = threading.Thread(target=process.wait, daemon=True)
        with contextlib.suppress(RuntimeError):
            waiter.start()
            waiter.join(2)
        print(json.dumps({"ok": False, "error": category}))
        return 1
    except BaseException:
        _signal_group(process.pid, signal.SIGTERM)
        raise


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


def _process_identity(pid: int) -> dict[str, str] | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return {
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "start_time": fields[19],
            "session": fields[3],
        }
    except (OSError, IndexError):
        return None


def _owned_pidfd(pid: int, identity: Any) -> int | None:
    if not isinstance(identity, dict) or _process_identity(pid) != identity:
        return None
    descriptor = _pidfd_call("pidfd_open", pid, 0)
    if _process_identity(pid) != identity:
        os.close(descriptor)
        return None
    return descriptor


def _pidfd_call(name: str, descriptor: int, value: int) -> int:
    native = getattr(os if name == "pidfd_open" else signal, name, None)
    if native is not None:
        result = native(descriptor, value)
        return 0 if result is None else int(result)
    try:
        function = getattr(ctypes.CDLL(None, use_errno=True), name)
    except AttributeError as error:
        raise TransportFailure("helper_lifecycle_failure") from error
    function.restype = ctypes.c_int
    if name == "pidfd_open":
        function.argtypes = [ctypes.c_int, ctypes.c_uint]
        result = function(descriptor, value)
    else:
        function.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        result = function(descriptor, value, None, 0)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return int(result)


def _owned_session_pidfds(pid: int, identity: Any) -> list[int]:
    if not isinstance(identity, dict) or _process_identity(pid) != identity:
        return []
    descriptors: list[int] = []
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            member_pid = int(entry.name)
            member = _process_identity(member_pid)
            if member is None or member["session"] != str(pid):
                continue
            with contextlib.suppress(ProcessLookupError):
                descriptor = _owned_pidfd(member_pid, member)
                if descriptor is not None:
                    descriptors.append(descriptor)
        if _process_identity(pid) == identity:
            return descriptors
    except BaseException:
        for descriptor in descriptors:
            os.close(descriptor)
        raise
    for descriptor in descriptors:
        os.close(descriptor)
    return []


def _pidfd_exited(descriptor: int, timeout: float = 0) -> bool:
    """Wait up to timeout seconds for the identity-fenced exit notification."""
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _terminate_status(status_path: Path) -> None:
    """Stop helper-owned processes using the recorded identity fences."""
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TransportFailure("helper_lifecycle_failure") from None
    except (OSError, json.JSONDecodeError) as error:
        raise TransportFailure("helper_lifecycle_failure") from error
    if not isinstance(status, dict) or not isinstance(status.get("children", []), list):
        raise TransportFailure("helper_lifecycle_failure")
    if status.get("stopped") is True:
        return
    pids = status.get("children", []).copy()
    if any(type(pid) is not int or pid <= 0 for pid in pids):
        raise TransportFailure("helper_lifecycle_failure")
    pid = status.get("pid")
    if type(pid) is int and pid > 0:
        pids.append(pid)
    elif status.get("ready") is not False:
        raise TransportFailure("helper_lifecycle_failure")
    identities = status.get("process_identities", {})
    if not isinstance(identities, dict):
        raise TransportFailure("helper_lifecycle_failure")
    for owned_pid in pids:
        identity = identities.get(str(owned_pid))
        if (
            not isinstance(identity, dict)
            or set(identity) != {"boot_id", "start_time", "session"}
            or any(
                not isinstance(value, str) or not value for value in identity.values()
            )
        ) and _process_identity(owned_pid) is not None:
            raise TransportFailure("helper_lifecycle_failure")
    descriptors: list[int] = []
    try:
        if status.get("starting") is True:
            if type(pid) is not int or pid <= 0:
                raise TransportFailure("helper_lifecycle_failure")
            try:
                descriptor = _owned_pidfd(pid, identities.get(str(pid)))
            except ProcessLookupError:
                descriptor = None
            if descriptor is None:
                try:
                    probe = _pidfd_call("pidfd_open", pid, 0)
                except ProcessLookupError:
                    pass
                else:
                    os.close(probe)
                    raise TransportFailure("helper_lifecycle_failure")
                pids = [owned_pid for owned_pid in pids if owned_pid != pid]
            else:
                descriptors.append(descriptor)
                if not _pidfd_exited(descriptor):
                    with contextlib.suppress(ProcessLookupError):
                        _pidfd_call("pidfd_send_signal", descriptor, signal.SIGTERM)
                    # The helper exits about 8 ms after it publishes `stopped` (20 runs
                    # of the real serve path), so this wake ends with the receipt. A
                    # hang after it stays inside the old 2 s window; a receipt watch
                    # would add a file-notify mechanism for those 8 ms.
                    exited = _pidfd_exited(descriptor, STOP_EXIT_WAIT_SEC)
                    current = json.loads(status_path.read_text(encoding="utf-8"))
                    if current.get("stopped") is True:
                        return
                    if not exited:
                        raise TransportFailure("helper_lifecycle_failure")
                descriptors.remove(descriptor)
                os.close(descriptor)
                pids = [owned_pid for owned_pid in pids if owned_pid != pid]
        for owned_pid in pids:
            descriptors.extend(
                _owned_session_pidfds(owned_pid, identities.get(str(owned_pid)))
            )
        for descriptor in descriptors:
            with contextlib.suppress(ProcessLookupError):
                _pidfd_call("pidfd_send_signal", descriptor, signal.SIGTERM)
        if descriptors:
            time.sleep(0.5)
        for descriptor in descriptors:
            with contextlib.suppress(ProcessLookupError):
                _pidfd_call("pidfd_send_signal", descriptor, signal.SIGKILL)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="operation", required=True)
    for operation in ("start", "serve"):
        command = subparsers.add_parser(operation)
        command.add_argument("config", type=Path)
        command.add_argument("socket", type=Path)
        command.add_argument("status", type=Path)
        if operation == "serve":
            command.add_argument("--startup-fd", type=int)
    request = subparsers.add_parser("request")
    request.add_argument("socket", type=Path)
    request.add_argument("payload_file", type=Path)
    close = subparsers.add_parser("close")
    close.add_argument("socket", type=Path)
    close.add_argument("status", type=Path)
    stop = subparsers.add_parser("stop")
    stop.add_argument("status", type=Path)
    args = parser.parse_args()
    if args.operation == "serve":
        return asyncio.run(
            _serve(args.config, args.socket, args.status, args.startup_fd)
        )
    if args.operation == "start":
        try:
            return _start(args.config, args.socket, args.status)
        except BaseException:
            print(json.dumps({"ok": False, "error": "helper_lifecycle_failure"}))
            return 1
    if args.operation == "request":
        try:
            try:
                with args.payload_file.open("rb") as stream:
                    payload = stream.read(MAX_REQUEST + 1)
            finally:
                args.payload_file.unlink(missing_ok=True)
            if len(payload) > MAX_REQUEST:
                raise TransportFailure("helper_request_too_large")
            response = asyncio.run(_socket_request(args.socket, payload.decode()))
        except TransportFailure as error:
            response = {"ok": False, "error": error.category}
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
