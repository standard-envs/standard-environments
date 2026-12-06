"""Connect a trusted local PTY and fixed dashboard to the spike relay."""

from __future__ import annotations

import asyncio
import base64
import codecs
import contextlib
import errno
import fcntl
import http.client
import ipaddress
import json
import os
import pty
import signal
import struct
import termios
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from scripts.trace_studio_spike.browser_origins import (
    SyntheticHttpsProfile,
    validate_browser_origin,
)

CHILD_ENV_KEYS = frozenset(
    {"PATH", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SHELL", "USER", "LOGNAME"}
)
REQUEST_HEADERS = frozenset(
    {"accept", "accept-language", "content-type", "x-review-token"}
)
READ_ONLY_DASHBOARD_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
WRITE_OUTCOME_UNKNOWN_CODE = "write_outcome_unknown"
SYNTHETIC_DASHBOARD_ENDPOINTS = frozenset(
    {
        ("GET", path)
        for path in (
            "/",
            "/app.js",
            "/style.css",
            "/api/state",
            "/api/session",
            "/api/graph",
        )
    }
    | {("POST", "/api/spike-write")}
)
RESPONSE_HEADERS = frozenset(
    {
        "content-type",
        "cache-control",
        "content-security-policy",
        "x-content-type-options",
    }
)
# The terminal ioctl represents row and column counts as unsigned shorts.
_MAX_WINSIZE_DIMENSION = (1 << 16) - 1


def valid_terminal_dimension(value: object) -> bool:
    """Check that the dimension can be stored in the terminal's winsize struct."""
    return type(value) is int and 0 < value <= _MAX_WINSIZE_DIMENSION


class PtySession:
    """Own one local terminal with an explicit child environment."""

    def __init__(
        self,
        argv: tuple[str, ...],
        *,
        home: Path,
        env: Mapping[str, str],
        cwd: Path | None = None,
        cols: int = 100,
        rows: int = 30,
    ) -> None:
        """Accept only fixed argv and caller-selected non-secret environment keys."""
        if (
            not isinstance(argv, tuple)
            or not argv
            or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
        ):
            raise ValueError("argv must be a nonempty tuple of strings")
        if set(env) - CHILD_ENV_KEYS:
            raise ValueError("child environment contains an unapproved key")
        if not home.is_absolute() or not home.is_dir():
            raise ValueError("home must be an existing absolute scratch directory")
        self.argv = argv
        self.home = home.resolve()
        self.env = {**env, "HOME": str(self.home)}
        self.cwd = (cwd or self.home).resolve()
        self.cols, self.rows = cols, rows
        self.pid: int | None = None
        self.master_fd: int | None = None
        self.returncode: int | None = None
        self._output: asyncio.Queue[str] = asyncio.Queue()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._waiter: asyncio.Task[None] | None = None
        self._eof = False
        self._closed = False

    async def start(self) -> None:
        """Fork a controlling terminal and exec without inheriting host env."""
        if self._closed:
            raise RuntimeError("PTY is closed")
        if self.pid is not None:
            return
        await self.resize(self.cols, self.rows)
        pid, master = pty.fork()
        if pid == 0:
            try:
                os.chdir(self.cwd)
                os.execvpe(self.argv[0], self.argv, self.env)
            except BaseException:
                os._exit(127)
        self.pid, self.master_fd = pid, master
        self._waiter = asyncio.create_task(self._wait_child())
        os.set_blocking(master, False)
        await self.resize(self.cols, self.rows)

    def _finish_output(self) -> None:
        """Remove readiness registration and publish terminal EOF once."""
        if self._eof:
            return
        self._eof = True
        if self.master_fd is not None:
            asyncio.get_running_loop().remove_reader(self.master_fd)
        final = self._decoder.decode(b"", final=True)
        if final:
            self._output.put_nowait(final)
        self._output.put_nowait("")

    def _read_ready(self) -> None:
        """Read output only when the kernel reports terminal readiness."""
        if self.master_fd is None:
            return
        try:
            data = os.read(self.master_fd, 65536)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            data = b""
        if not data:
            self._finish_output()
        elif output := self._decoder.decode(data):
            asyncio.get_running_loop().remove_reader(self.master_fd)
            self._output.put_nowait(output)

    async def _wait_child(self) -> None:
        """Reap the exact child with a blocking wait off the event loop."""
        assert self.pid is not None
        _, status = await asyncio.to_thread(os.waitpid, self.pid, 0)
        self.returncode = os.waitstatus_to_exitcode(status)

    async def read(self) -> str:
        """Return the next output chunk, or an empty string at EOF."""
        if self._eof and self._output.empty():
            return ""
        if not self._output.empty():
            return self._output.get_nowait()
        master = self.master_fd
        loop = asyncio.get_running_loop()
        if master is not None:
            loop.add_reader(master, self._read_ready)
        try:
            return await self._output.get()
        finally:
            if master is not None and self.master_fd == master:
                loop.remove_reader(master)

    async def write(self, data: str) -> None:
        """Write all UTF-8 input, waiting for kernel writable events as needed."""
        if self.master_fd is None or self._closed:
            raise RuntimeError("PTY is not running")
        master = self.master_fd
        remaining = memoryview(data.encode())
        loop = asyncio.get_running_loop()
        while remaining:
            try:
                remaining = remaining[os.write(master, remaining) :]
            except BlockingIOError:
                ready = loop.create_future()

                def writable(future: asyncio.Future[None] = ready) -> None:
                    """Wake a blocked write once without double-set callbacks."""
                    if not future.done():
                        future.set_result(None)

                loop.add_writer(master, writable)
                try:
                    await ready
                finally:
                    loop.remove_writer(master)

    async def resize(self, cols: int, rows: int) -> None:
        """Apply positive dimensions representable by the terminal ioctl."""
        if not (valid_terminal_dimension(cols) and valid_terminal_dimension(rows)):
            raise ValueError("terminal dimensions must fit positive unsigned shorts")
        dimensions = struct.pack("HHHH", rows, cols, 0, 0)
        self.cols, self.rows = cols, rows
        if self.master_fd is not None:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, dimensions)

    async def close(self) -> None:
        """Close terminal access and terminate its foreground and owner groups."""
        if self._closed:
            return
        self._closed = True
        groups = {self.pid} if self.pid else set()
        if self.master_fd is not None:
            with contextlib.suppress(OSError):
                groups.add(os.tcgetpgrp(self.master_fd))
            self._finish_output()
            os.close(self.master_fd)
            self.master_fd = None

        def signal_groups(signum: signal.Signals) -> None:
            """Signal groups, with the owned PID as the macOS sandbox fallback."""
            for group in groups:
                if group is None or group <= 0:
                    continue
                with contextlib.suppress(ProcessLookupError):
                    try:
                        os.killpg(group, signum)
                    except PermissionError:
                        if group != self.pid:
                            raise
                        os.kill(group, signum)

        signal_groups(signal.SIGTERM)
        if self._waiter is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._waiter), timeout=1)
            except TimeoutError:
                signal_groups(signal.SIGKILL)
                await self._waiter
        signal_groups(signal.SIGKILL)


def _loopback_origin(value: str, *, scheme: str) -> str:
    """Validate an origin without DNS lookups or ambient proxy configuration."""
    parsed = urlsplit(value)
    host = parsed.hostname
    if host != "localhost":
        try:
            if host is None or not ipaddress.ip_address(host).is_loopback:
                raise ValueError("loopback host required")
        except ValueError as exc:
            raise ValueError("loopback host required") from exc
    if (
        parsed.scheme != scheme
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("a plain loopback origin is required")
    _ = parsed.port
    return f"{scheme}://{parsed.netloc}"


@dataclass(frozen=True)
class LauncherConfig:
    """Hold trusted relay credentials and the sole permitted local dashboard."""

    relay_url: str
    token: str = field(repr=False)
    dashboard_origin: str
    relay_origin: str
    reconnect_delay: float = 0.1
    refresh_terminal: Callable[[], Awaitable[None]] | None = None
    https_profile: SyntheticHttpsProfile | None = None
    dashboard_request: Callable[[dict], Awaitable[dict]] | None = None

    def __post_init__(self) -> None:
        """Reject unapproved endpoints before creating a child or connection."""
        object.__setattr__(
            self,
            "dashboard_origin",
            _loopback_origin(self.dashboard_origin, scheme="http"),
        )
        if self.https_profile is None:
            if self.dashboard_request is not None:
                raise ValueError(
                    "The dashboard bridge requires the synthetic HTTPS profile."
                )
            parsed = urlsplit(self.relay_url)
            if (
                parsed.scheme != "ws"
                or parsed.hostname != "127.0.0.1"
                or parsed.port is None
                or not 0 < parsed.port < 65536
                or parsed.netloc != f"127.0.0.1:{parsed.port}"
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("relay must use a numeric 127.0.0.1 ws URL")
            if not parsed.path.startswith("/launcher/") or not self.token:
                raise ValueError("launcher endpoint and token are required")
            object.__setattr__(
                self,
                "relay_origin",
                validate_browser_origin(self.relay_origin, role="relay"),
            )
            if parsed.port != (urlsplit(self.relay_origin).port or 80):
                raise ValueError("relay transport and browser ports must match")
        elif (
            self.relay_origin != self.https_profile.relay_origin
            or self.dashboard_origin != "http://127.0.0.1:9093"
            or self.relay_url != self.https_profile.launcher_url
            or not self.token
            or not callable(self.dashboard_request)
        ):
            raise ValueError(
                "An exact TLS generation and dashboard bridge are required."
            )
        if self.reconnect_delay < 0:
            raise ValueError("reconnect delay must be nonnegative")


def _dashboard_path(value: str) -> str:
    """Accept a root-relative request target without ambiguous path traversal."""
    parsed = urlsplit(value)
    decoded = parsed.path
    while (next_value := unquote(decoded)) != decoded:
        decoded = next_value
    if (
        not value.startswith("/")
        or value.startswith("//")
        or parsed.scheme
        or parsed.netloc
        or parsed.fragment
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in decoded)
        or any(part in {".", ".."} for part in decoded.split("/"))
    ):
        raise ValueError("invalid dashboard path")
    return value


def _prepare_dashboard_request(config: LauncherConfig, message: dict) -> dict:
    """Validate dashboard policy before either fixed transport sees the request."""
    method = message["method"]
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
        raise ValueError("invalid dashboard method")
    path = _dashboard_path(message["path"])
    incoming = {key.lower(): value for key, value in message["headers"].items()}
    origin = incoming.get("origin")
    if origin is not None and origin != config.relay_origin:
        raise ValueError("untrusted dashboard origin")
    if method not in READ_ONLY_DASHBOARD_METHODS and origin != config.relay_origin:
        raise ValueError("dashboard writes require the trusted relay origin")
    headers = {key: value for key, value in incoming.items() if key in REQUEST_HEADERS}
    if origin is not None:
        headers["origin"] = origin
    body = message.get("body", "")
    base64.b64decode(body, validate=True)
    if (
        config.https_profile is not None
        and (method, path) not in SYNTHETIC_DASHBOARD_ENDPOINTS
    ):
        raise ValueError("unsupported synthetic dashboard endpoint")
    return {
        "id": message.get("id"),
        "method": method,
        "path": path,
        "headers": headers,
        "body": body,
    }


async def dispatch_dashboard_request(config: LauncherConfig, message: dict) -> dict:
    """Use the fixed command bridge only for the explicit synthetic HTTPS profile."""
    if config.https_profile is None:
        return await asyncio.to_thread(_dashboard_request, config, message)
    try:
        prepared = _prepare_dashboard_request(config, message)
    except (KeyError, TypeError, ValueError, AttributeError):
        return {
            "type": "dashboard_response",
            "id": message.get("id"),
            "status": 400,
            "headers": {},
            "body": "",
        }
    assert config.dashboard_request is not None
    try:
        response = await config.dashboard_request(prepared)
    except OSError:
        response = {"status": 502, "headers": {}, "body": ""}
        if prepared["method"] not in READ_ONLY_DASHBOARD_METHODS:
            response["error"] = WRITE_OUTCOME_UNKNOWN_CODE
    return {**response, "type": "dashboard_response", "id": message.get("id")}


def _dashboard_request(config: LauncherConfig, message: dict) -> dict:
    """Forward a request to one fixed upstream while retaining its review token."""
    request_id = message.get("id")
    write_started = False
    try:
        if config.https_profile is not None:
            raise ValueError("Synthetic HTTPS dashboards require the command bridge.")
        prepared = _prepare_dashboard_request(config, message)
        method, path, incoming = (
            prepared[key] for key in ("method", "path", "headers")
        )
        headers = dict(incoming)
        if "origin" in headers:
            headers["origin"] = config.dashboard_origin
        upstream = urlsplit(config.dashboard_origin)
        hostname = upstream.hostname
        assert hostname is not None
        headers["host"] = upstream.netloc
        body = base64.b64decode(prepared["body"], validate=True)
        connection = http.client.HTTPConnection(
            "127.0.0.1" if hostname == "localhost" else hostname,
            upstream.port,
            timeout=10,
        )
        try:
            write_started = method not in READ_ONLY_DASHBOARD_METHODS
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            result = {
                "status": response.status,
                "headers": {
                    key.lower(): value
                    for key, value in response.getheaders()
                    if key.lower() in RESPONSE_HEADERS
                },
                "body": base64.b64encode(response.read()).decode("ascii"),
            }
        finally:
            connection.close()
    except (KeyError, TypeError, ValueError, AttributeError):
        result = {"status": 400, "headers": {}, "body": ""}
    except (OSError, http.client.HTTPException):
        result = {"status": 502, "headers": {}, "body": ""}
        if write_started:
            result["error"] = WRITE_OUTCOME_UNKNOWN_CODE
    return {"type": "dashboard_response", "id": request_id, **result}


async def _send_output(
    websocket: ClientConnection, terminal: PtySession, pending: list[str]
) -> None:
    """Keep an unsent output chunk across WebSocket reconnects."""
    while True:
        if not pending:
            pending.append(await terminal.read())
        if pending[0] == "":
            return
        await websocket.send(json.dumps({"type": "pty", "data": pending[0]}))
        pending.clear()


async def _receive_commands(
    websocket: ClientConnection, terminal: PtySession, config: LauncherConfig
) -> None:
    """Dispatch terminal commands and dashboard exchanges on the trusted link."""
    tasks: set[asyncio.Future] = set()
    writer: asyncio.Task[None] | None = None
    receive: asyncio.Future[str | bytes | None] | None = None
    frames = aiter(websocket)

    async def respond(message: dict) -> None:
        """Send a dashboard result without blocking terminal command receipt."""
        response = await dispatch_dashboard_request(config, message)
        with contextlib.suppress(ConnectionClosed):
            await websocket.send(json.dumps(response))

    try:
        while True:
            receive = asyncio.ensure_future(anext(frames, None))
            if writer is not None:
                await asyncio.wait(
                    {receive, writer}, return_when=asyncio.FIRST_COMPLETED
                )
                if writer.done():
                    await writer
                    writer = None
            raw = await receive
            if raw is None:
                return
            message = json.loads(raw)
            match message.get("type"):
                case "input":
                    if writer is not None:
                        await writer
                    writer = asyncio.create_task(terminal.write(message["data"]))
                case "resize":
                    await terminal.resize(message["cols"], message["rows"])
                case "refresh":
                    if config.refresh_terminal is not None:
                        await config.refresh_terminal()
                case "dashboard_request":
                    task = asyncio.create_task(respond(message))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
    finally:
        if receive is not None:
            tasks.add(receive)
        if writer is not None:
            tasks.add(writer)
        for outstanding in tasks:
            outstanding.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _exchange(
    websocket: ClientConnection,
    terminal: PtySession,
    config: LauncherConfig,
    pending: list[str],
) -> bool:
    """Run both directions until disconnection or terminal EOF."""
    output = asyncio.create_task(_send_output(websocket, terminal, pending))
    commands = asyncio.create_task(_receive_commands(websocket, terminal, config))
    closed = asyncio.create_task(websocket.wait_closed())
    try:
        done, _ = await asyncio.wait(
            {output, commands, closed}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
        return output in done
    finally:
        output.cancel()
        commands.cancel()
        closed.cancel()
        await asyncio.gather(output, commands, closed, return_exceptions=True)


# polling-allowed: retry run_launcher backs off only on transport failure
async def run_launcher(config: LauncherConfig, terminal: PtySession) -> None:
    """Start once, reconnect on transport failure, and tear down on revoke or exit."""
    pending: list[str] = []
    try:
        await terminal.start()
        while True:
            websocket = None
            try:
                async with connect(
                    config.relay_url,
                    proxy=None,
                    ping_interval=None,
                    additional_headers=(
                        {"Authorization": f"Bearer {config.token}"}
                        if config.https_profile is not None
                        else None
                    ),
                ) as websocket:
                    if config.https_profile is None:
                        await websocket.send(config.token)
                    if await _exchange(websocket, terminal, config, pending):
                        return
            except InvalidStatus as error:
                if error.response.status_code == 403:
                    return
                raise
            except (OSError, ConnectionClosed):
                if websocket is not None and websocket.close_code == 4403:
                    return
            if websocket is not None and websocket.close_code == 4403:
                return
            await asyncio.sleep(config.reconnect_delay)
    finally:
        await terminal.close()
