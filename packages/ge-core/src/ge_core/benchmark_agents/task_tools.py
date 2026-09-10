"""Host-side access to task-owned stdio MCP servers through Harbor."""

import asyncio
import contextlib
import copy
import json
import math
import re
import shlex
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.models.task.config import MCPServerConfig, TaskOS

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
VALID_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HELPER_ERRORS = {
    "helper_internal_failure": "Task-tools helper failed internally",
    "helper_lifecycle_failure": "Task-tools helper lifecycle failed",
    "helper_request_too_large": "Task-tools helper request exceeds 64 KiB",
    "helper_transport_failure": "Task-tools helper transport failed",
    "malformed_helper_request": "Task-tools helper request is malformed",
    "malformed_mcp_envelope": "malformed MCP JSON-RPC envelope",
    "malformed_mcp_json": "malformed MCP JSON response",
    "malformed_mcp_result": "malformed MCP result",
    "malformed_pagination_cursor": "malformed MCP pagination cursor",
    "malformed_tool_catalog": "malformed MCP tool catalog",
    "malformed_tool_input_schema": "malformed MCP tool input schema",
    "mcp_eof": "MCP server reached EOF",
    "mcp_json_rpc_failure": "MCP JSON-RPC request failed",
    "mcp_response_too_large": "MCP response exceeds 8 MiB",
    "mcp_session_unavailable": "MCP session is unavailable",
    "mcp_timeout": "MCP request timed out",
    "mismatched_mcp_response_id": "mismatched MCP response id",
    "repeated_pagination_cursor": "repeated MCP pagination cursor",
    "tool_catalog_too_large": "MCP catalog exceeds 4096 tools",
    "unknown_mcp_server": "Unknown MCP server",
    "unsupported_helper_operation": "Unsupported task-tools helper operation",
    "unsupported_protocol_version": "Unsupported MCP protocol version",
}


class TaskToolError(RuntimeError):
    """A task MCP transport or JSON-RPC failure."""


class HarborTaskTools:
    """Keep task MCP sessions inside one supplied Harbor environment."""

    def __init__(
        self,
        environment: BaseEnvironment,
        servers: list[MCPServerConfig],
        *,
        timeout_sec: float = 60,
    ) -> None:
        self._validate(environment, servers, timeout_sec)
        self._environment = environment
        self._servers = list(servers)
        self._timeout_sec = float(timeout_sec)
        self._remote_dir = f"/tmp/ge-task-tools-{uuid4().hex}"
        self._helper_path = f"{self._remote_dir}/mcp_stdio.py"
        self._config_path = f"{self._remote_dir}/config.json"
        self._socket_path = f"{self._remote_dir}/tools.sock"
        self._status_path = f"{self._remote_dir}/status.json"
        self._created = False
        self._launch_attempted = False
        self._entered = False
        self._closed = False
        self._cleaned = False
        self._tools: list[dict[str, Any]] | None = None
        self._mapping: dict[str, tuple[str, str]] = {}

    @staticmethod
    def _validate(
        environment: BaseEnvironment,
        servers: list[MCPServerConfig],
        timeout_sec: float,
    ) -> None:
        if getattr(environment, "os", None) != TaskOS.LINUX:
            raise ValueError("HarborTaskTools supports POSIX environments only")
        if not servers:
            raise ValueError("servers must be a nonempty list")
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
            raise ValueError("timeout_sec must be a positive finite number")
        if not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("timeout_sec must be a positive finite number")
        names: set[str] = set()
        for server in servers:
            if server.name in names:
                raise ValueError("Duplicate MCP server name")
            names.add(server.name)
            if server.transport != "stdio":
                raise ValueError("HarborTaskTools supports stdio MCP servers only")
            if not isinstance(server.command, str) or not server.command.strip():
                raise ValueError("stdio MCP server command must be nonempty")
            if any(not isinstance(argument, str) for argument in server.args):
                raise ValueError("stdio MCP server arguments must be strings")

    async def __aenter__(self) -> "HarborTaskTools":
        if self._entered:
            raise TaskToolError("HarborTaskTools context cannot be re-entered")
        self._entered = True
        try:
            probe = await self._exec("python3 --version", timeout_sec=5)
            if probe.return_code:
                raise TaskToolError(
                    "Task environment requires an existing python3 interpreter"
                )
            create = await self._exec(
                f"umask 077 && mkdir {shlex.quote(self._remote_dir)} && "
                f"chmod 700 {shlex.quote(self._remote_dir)}",
                timeout_sec=5,
            )
            if create.return_code:
                raise TaskToolError("Could not create private task-tools directory")
            self._created = True
            await self._environment.upload_file(
                Path(__file__).with_name("mcp_stdio.py"), self._helper_path
            )
            config = {
                "timeout_sec": self._timeout_sec,
                "servers": [
                    {
                        "name": server.name,
                        "command": server.command,
                        "arguments": list(server.args),
                    }
                    for server in self._servers
                ],
            }
            with tempfile.TemporaryDirectory(
                prefix="ge-task-tools-config-"
            ) as directory:
                path = Path(directory) / "config.json"
                path.write_text(json.dumps(config), encoding="utf-8")
                await self._environment.upload_file(path, self._config_path)
            command = shlex.join(
                [
                    "python3",
                    self._helper_path,
                    "start",
                    self._config_path,
                    self._socket_path,
                    self._status_path,
                ]
            )
            self._launch_attempted = True
            result = await self._exec(
                command, timeout_sec=math.ceil(self._timeout_sec) + 5
            )
            self._decode_response(result, "start")
            return self
        except BaseException:
            await self._cleanup_bounded()
            raise

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self._cleanup_bounded()

    async def list_tools(self) -> list[dict[str, Any]]:
        self._require_active()
        catalog = await self._request({"op": "list"})
        if not isinstance(catalog, list):
            raise TaskToolError("Malformed task tool catalog")
        self._tools, self._mapping = self._public_catalog(catalog)
        return copy.deepcopy(self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._require_active()
        if not isinstance(arguments, dict):
            raise TaskToolError("Tool arguments must be a dictionary")
        if self._tools is None:
            await self.list_tools()
        target = self._mapping.get(name)
        if target is None:
            raise TaskToolError("Unknown tool name")
        result = await self._request(
            {
                "op": "call",
                "server": target[0],
                "name": target[1],
                "arguments": arguments,
            }
        )
        if not isinstance(result, dict):
            raise TaskToolError("Malformed task tool result")
        return result

    async def _request(self, request: dict[str, Any]) -> Any:
        payload = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > MAX_REQUEST:
            raise TaskToolError("Task tool request exceeds 64 KiB argument-size limit")
        payload_path = f"{self._remote_dir}/request-{uuid4().hex}.json"
        try:
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as source:
                    source.write(payload)
                    source.flush()
                    await self._environment.upload_file(Path(source.name), payload_path)
                command = shlex.join(
                    [
                        "python3",
                        self._helper_path,
                        "request",
                        self._socket_path,
                        payload_path,
                    ]
                )
                result = await self._exec(
                    command, timeout_sec=math.ceil(self._timeout_sec) + 5
                )
            finally:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        self._environment.exec(
                            command=shlex.join(["rm", "-f", "--", payload_path]),
                            timeout_sec=3,
                        ),
                        timeout=3,
                    )
        except asyncio.CancelledError:
            await self._cleanup_bounded()
            raise
        return self._decode_response(result, "request")

    def _public_catalog(
        self, catalog: list[Any]
    ) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str]]]:
        normalized: list[tuple[str, str, dict[str, Any]]] = []
        counts: dict[str, int] = {}
        identities: set[tuple[str, str]] = set()
        for entry in catalog:
            if not isinstance(entry, dict) or not isinstance(entry.get("server"), str):
                raise TaskToolError("Malformed task tool catalog entry")
            tool = entry.get("tool")
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                raise TaskToolError("Malformed task tool definition")
            if not isinstance(tool.get("inputSchema"), dict):
                raise TaskToolError("Malformed task tool input schema")
            name = tool["name"]
            identity = (entry["server"], name)
            if identity in identities:
                raise TaskToolError("Duplicate task tool identity")
            identities.add(identity)
            normalized.append((entry["server"], name, tool))
            counts[name] = counts.get(name, 0) + 1
        reserved = {
            name
            for _, name, _ in normalized
            if counts[name] == 1 and VALID_TOOL_NAME.fullmatch(name)
        }
        used = set(reserved)
        aliases: dict[tuple[str, str], str] = {}
        for server, original in sorted(identities):
            if original in reserved:
                continue
            base = self._alias(server, original)
            public = base
            suffix_number = 1
            while public in used:
                suffix = f"__{suffix_number}"
                public = base[: 64 - len(suffix)] + suffix
                suffix_number += 1
            used.add(public)
            aliases[(server, original)] = public
        public_tools: list[dict[str, Any]] = []
        mapping: dict[str, tuple[str, str]] = {}
        for server, original, tool in normalized:
            public = original if original in reserved else aliases[(server, original)]
            function: dict[str, Any] = {
                "name": public,
                "parameters": copy.deepcopy(tool["inputSchema"]),
            }
            if "description" in tool:
                function["description"] = tool["description"]
            public_tools.append({"type": "function", "function": function})
            mapping[public] = (server, original)
        return public_tools, mapping

    @staticmethod
    def _alias(server: str, name: str) -> str:
        def clean(value: str) -> str:
            cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", value)
            return cleaned or "tool"

        return f"{clean(server)}__{clean(name)}"[:64]

    def _decode_response(self, result: ExecResult, operation: str) -> Any:
        output = result.stdout or ""
        if len(output.encode("utf-8")) > MAX_RESPONSE:
            raise TaskToolError("Task-tools helper response exceeds 8 MiB")
        try:
            response = json.loads(output)
        except json.JSONDecodeError:
            raise TaskToolError(
                f"Task-tools helper returned malformed {operation} output"
            ) from None
        if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
            raise TaskToolError("Task-tools helper returned a malformed envelope")
        if result.return_code or not response["ok"]:
            category = response.get("error")
            message = HELPER_ERRORS.get(category) if isinstance(category, str) else None
            if message is None:
                message = f"Task-tools helper {operation} failed safely"
            raise TaskToolError(message)
        return response.get("result")

    async def _exec(self, command: str, *, timeout_sec: int) -> ExecResult:
        try:
            return await self._environment.exec(
                command=command, timeout_sec=timeout_sec
            )
        except asyncio.CancelledError:
            raise
        except BaseException:
            raise TaskToolError(
                "Harbor task-tools transport execution failed"
            ) from None

    async def _cleanup_bounded(self) -> None:
        if self._cleaned:
            return
        self._closed = True

        async def cleanup() -> None:
            if self._created and self._launch_attempted:
                close = shlex.join(
                    [
                        "python3",
                        self._helper_path,
                        "close",
                        self._socket_path,
                        self._status_path,
                    ]
                )
                needs_stop = True
                try:
                    result = await self._environment.exec(command=close, timeout_sec=3)
                    needs_stop = bool(result.return_code)
                except Exception:
                    pass
                if needs_stop:
                    stop = shlex.join(
                        ["python3", self._helper_path, "stop", self._status_path]
                    )
                    result = await self._environment.exec(command=stop, timeout_sec=3)
                    if result.return_code:
                        return
            if self._created:
                remove = shlex.join(["rm", "-rf", "--", self._remote_dir])
                result = await self._environment.exec(command=remove, timeout_sec=3)
                if result.return_code:
                    return
            self._cleaned = True

        task = asyncio.create_task(cleanup())
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=7)
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(task, timeout=1)
            raise
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(task, timeout=1)
        except Exception:
            pass

    def _require_active(self) -> None:
        if not self._entered or self._closed:
            raise TaskToolError(
                "HarborTaskTools must be used inside its active context"
            )
