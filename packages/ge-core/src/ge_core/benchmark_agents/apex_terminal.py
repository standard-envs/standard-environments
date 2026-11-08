"""Private persistent APEX-SWE terminal transport through Harbor."""

import asyncio
import contextlib
import math
import shlex
from contextvars import copy_context
from copy import deepcopy
from typing import Any
from uuid import uuid4

from harbor.environments.base import BaseEnvironment

VISIBLE_OUTPUT_BYTES = 10_000
SNAPSHOT_CHARACTERS = 200_000
SNAPSHOT_OMISSION = "\n[... terminal snapshot content omitted ...]\n"
COMMAND_BYTES = 65_536
PREFLIGHT_TIMEOUT_SEC = 10
SESSION_NAME = "apex"
PANE_TARGET = f"{SESSION_NAME}:0.0"


class ApexTerminalError(RuntimeError):
    """An APEX terminal lifecycle or Harbor transport failure."""


class ApexTerminal:
    """Own one private tmux server inside a supplied Harbor environment."""

    def __init__(
        self, environment: BaseEnvironment, *, timeout_sec: float = 120
    ) -> None:
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
            raise ValueError("timeout_sec must be a positive finite number")
        if not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("timeout_sec must be a positive finite number")
        self._environment = environment
        self._timeout_sec = float(timeout_sec)
        self._server_name = f"ge-apex-{uuid4().hex}"
        self._tmux_path = "tmux"
        self._tail_path = "tail"
        self._rm_path = "rm"
        self._entered = False
        self._enter_attempted = False
        self._closed = False
        self._server_may_exist = False
        self._started = False
        self._previous_buffer: str | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_deadline: float | None = None
        self._pending_actions: dict[str, dict[str, Any]] = {}

    async def __aenter__(self) -> "ApexTerminal":
        if self._enter_attempted:
            raise ApexTerminalError("ApexTerminal context cannot be re-entered")
        self._enter_attempted = True
        try:
            tmux_path = (
                await self._checked_exec(
                    "command -v tmux",
                    timeout_sec=PREFLIGHT_TIMEOUT_SEC,
                    operation="locate preinstalled tmux",
                    failure="Task environment requires preinstalled tmux",
                )
            ).strip()
            if not tmux_path.startswith("/") or "\n" in tmux_path:
                raise ApexTerminalError(
                    "Task environment returned an invalid tmux path"
                )
            self._tmux_path = tmux_path
            for tool, attribute in (("tail", "_tail_path"), ("rm", "_rm_path")):
                tool_path = (
                    await self._checked_exec(
                        f"command -v {tool}",
                        timeout_sec=PREFLIGHT_TIMEOUT_SEC,
                        operation=f"locate preinstalled {tool}",
                        failure=f"Task environment requires preinstalled {tool}",
                    )
                ).strip()
                if not tool_path.startswith("/") or "\n" in tool_path:
                    raise ApexTerminalError(
                        f"Task environment returned an invalid {tool} path"
                    )
                setattr(self, attribute, tool_path)
            await self._checked_exec(
                shlex.join([self._tmux_path, "-V"]),
                timeout_sec=PREFLIGHT_TIMEOUT_SEC,
                operation="check preinstalled tmux",
                failure="Task environment requires preinstalled tmux",
            )
            await self._checked_exec(
                "command -v bash",
                timeout_sec=PREFLIGHT_TIMEOUT_SEC,
                operation="check preinstalled bash",
                failure="Task environment requires preinstalled bash",
            )
            self._server_may_exist = True
            await self._checked_exec(
                shlex.join(
                    [
                        self._tmux_path,
                        "-L",
                        self._server_name,
                        "-f",
                        "/dev/null",
                        "new-session",
                        "-d",
                        "-x",
                        "160",
                        "-y",
                        "40",
                        "-c",
                        "/app",
                        "-s",
                        SESSION_NAME,
                        "bash",
                    ]
                ),
                timeout_sec=PREFLIGHT_TIMEOUT_SEC,
                operation="start private tmux server",
            )
            self._started = True
            await self._checked_exec(
                self._tmux("set-option", "-g", "history-limit", "2000"),
                timeout_sec=PREFLIGHT_TIMEOUT_SEC,
                operation="limit private tmux history",
            )
        except BaseException:
            await self._cleanup_after_primary()
            raise
        self._entered = True
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        self._entered = False
        if exc is None:
            await self._cleanup_copied()
        else:
            await self._cleanup_after_primary()
        return False

    async def execute(
        self, command: str, *, duration: float | None = None
    ) -> dict[str, Any]:
        """Run literal command text through the active private terminal.

        A duration-bounded command also signals the durable token its final wait reads.
        """
        self._require_active()
        self._validate_command(command)
        if duration is not None and (
            isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not math.isfinite(duration)
            or duration < 0
        ):
            raise ValueError("duration must be a nonnegative finite number")
        buffer_name = f"ge-apex-buffer-{uuid4().hex}"
        completion_token = f"ge-apex-done-{uuid4().hex}"
        status_name = f"ge-apex-status-{uuid4().hex}"
        completion = self._tmux("wait-for", "-S", completion_token)
        signals = [completion]
        if duration is not None:
            signals.append(
                self._tmux("wait-for", "-S", self._durable_token(status_name))
            )
        set_status = self._tmux("set-environment", "-g", status_name)
        payload = (
            f"eval -- {shlex.quote(command)}; "
            "__ge_apex_status=$?; "
            f'{set_status} "$__ge_apex_status"; '
            f"{'; '.join(signals)}\n"
        )
        load = (
            f"printf %s {shlex.quote(payload)} | "
            f"{self._tmux('load-buffer', '-b', buffer_name, '-')}"
        )
        try:
            await self._checked_exec(
                load,
                timeout_sec=self._timeout_sec,
                operation="stage terminal command",
            )
            await self._checked_exec(
                self._tmux(
                    "paste-buffer",
                    "-d",
                    "-b",
                    buffer_name,
                    "-t",
                    PANE_TARGET,
                ),
                timeout_sec=self._timeout_sec,
                operation="paste terminal command",
            )
            wait = self._checked_exec(
                self._tmux("wait-for", completion_token),
                timeout_sec=self._timeout_sec,
                operation="wait for terminal completion",
            )
            completed = True
            if duration is None:
                await wait
            else:
                try:
                    await asyncio.wait_for(wait, timeout=float(duration))
                except TimeoutError:
                    completed = False
            visible = await self._capture(entire=False)
        except BaseException:
            await self._cleanup_after_primary()
            raise
        capped_visible = _cap_visible_output(visible)
        if not completed:
            self._pending_actions[status_name] = {
                "tool": "terminal",
                "command": command,
            }
            return {
                "success": True,
                "stdout": capped_visible,
                "stderr": None,
                "exit_code": None,
                "running": True,
                "terminal_state": capped_visible,
            }
        try:
            status = await self._checked_exec(
                self._tmux("show-environment", "-g", status_name),
                timeout_sec=self._timeout_sec,
                operation="read terminal exit status",
            )
        except BaseException:
            await self._cleanup_after_primary()
            raise
        exit_code = self._parse_exit_status(status)
        return {
            "success": exit_code == 0,
            "stdout": capped_visible,
            "stderr": None,
            "exit_code": exit_code,
            "terminal_state": capped_visible,
        }

    @property
    def has_running_actions(self) -> bool:
        return bool(self._pending_actions)

    async def poll_running_actions(self) -> list[dict[str, Any]]:
        """Return newly completed duration-bounded actions and their statuses."""
        self._require_active()
        completed = []
        for status_name, action in tuple(self._pending_actions.items()):
            show_status = self._tmux("show-environment", "-g", status_name)
            command = f"{show_status} 2>/dev/null || true"
            status = await self._checked_exec(
                command,
                timeout_sec=self._timeout_sec,
                operation="check terminal command status",
            )
            if status.strip().startswith(f"{status_name}="):
                exit_code = self._parse_exit_status(status)
                completed.append(
                    {
                        "action": deepcopy(action),
                        "result": {
                            "success": exit_code == 0,
                            "stdout": None,
                            "stderr": None,
                            "exit_code": exit_code,
                            "running": False,
                        },
                    }
                )
                del self._pending_actions[status_name]
        return completed

    async def wait_for_running_actions(self) -> list[dict[str, Any]]:
        """Wait within the tool deadline for all tracked actions to finish.

        A timeout, or a return with an action still pending, raises; callers abandon it.
        """
        if not self._pending_actions:
            return []
        waits = " && ".join(
            self._tmux("wait-for", self._durable_token(status_name))
            for status_name in self._pending_actions
        )
        async with asyncio.timeout(self._timeout_sec):
            await self._checked_exec(
                waits,
                timeout_sec=self._timeout_sec,
                operation="wait for terminal commands",
            )
            completed = await self.poll_running_actions()
        if self._pending_actions:
            raise ApexTerminalError("terminal ended before its commands finished")
        return completed

    @staticmethod
    def _durable_token(status_name: str) -> str:
        """Name the completion token that only the final wait consumes."""
        return f"{status_name}-wait"

    @staticmethod
    def _parse_exit_status(status: str) -> int:
        try:
            return int(status.strip().split("=", maxsplit=1)[1])
        except (IndexError, ValueError):
            raise ApexTerminalError(
                "terminal returned a malformed exit status"
            ) from None

    async def snapshot(self) -> str:
        """Return source-shaped incremental output from the active terminal."""
        self._require_active()
        try:
            current = await self._capture(entire=True)
            previous = self._previous_buffer
            self._previous_buffer = current
            suffix = _incremental_suffix(previous, current)
            if suffix is not None:
                return _cap_snapshot(f"New Terminal Output:\n{suffix}")
            if previous is None:
                return _cap_snapshot(f"Current Terminal Screen:\n{current}")
            visible = await self._capture(entire=False)
            return _cap_snapshot(f"Current Terminal Screen:\n{visible}")
        except BaseException:
            await self._cleanup_after_primary()
            raise

    def _tmux(self, *arguments: str) -> str:
        return shlex.join([self._tmux_path, "-L", self._server_name, *arguments])

    async def _capture(self, *, entire: bool) -> str:
        arguments = ["capture-pane", "-p"]
        if entire:
            arguments.extend(["-S", "-"])
        arguments.extend(["-t", PANE_TARGET])
        limit = SNAPSHOT_CHARACTERS if entire else VISIBLE_OUTPUT_BYTES
        capture_file = f"/tmp/ge-apex-capture-{uuid4().hex}"
        capture = self._tmux(*arguments)
        command = (
            f"{capture} > {capture_file}; "
            "capture_status=$?; "
            f"{self._tail_path} -c {limit} {capture_file}; "
            f"{self._rm_path} -f {capture_file}; "
            'exit "$capture_status"'
        )
        return await self._checked_exec(
            command,
            timeout_sec=self._timeout_sec,
            operation="capture private terminal pane",
        )

    async def _checked_exec(
        self,
        command: str,
        *,
        timeout_sec: float,
        operation: str,
        failure: str | None = None,
    ) -> str:
        try:
            result = await asyncio.wait_for(
                self._environment.exec(command=command, timeout_sec=timeout_sec),
                timeout=timeout_sec,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise TimeoutError(f"{operation} timed out") from None
        except BaseException:
            raise ApexTerminalError(f"{operation} transport execution failed") from None
        output = _validate_result(result, operation)
        if result.return_code:
            raise ApexTerminalError(failure or f"{operation} failed")
        return output

    async def _cleanup_copied(self) -> None:
        loop = asyncio.get_running_loop()
        if self._cleanup_task is None:
            self._cleanup_deadline = loop.time() + PREFLIGHT_TIMEOUT_SEC
            self._cleanup_task = copy_context().run(
                asyncio.create_task, self._cleanup_once()
            )
        task = self._cleanup_task
        deadline = self._cleanup_deadline
        assert deadline is not None
        owner = asyncio.current_task()
        cancellation_count = owner.cancelling() if owner is not None else 0
        pending_cancellation = cancellation_count > 0
        interrupted: asyncio.CancelledError | None = None
        timed_out = False

        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            except asyncio.CancelledError as error:
                current_count = owner.cancelling() if owner is not None else 0
                if pending_cancellation or current_count > cancellation_count:
                    pending_cancellation = False
                    cancellation_count = current_count
                    interrupted = error
                    continue
                break
            except TimeoutError:
                timed_out = True
                break
            except BaseException:
                break

        if timed_out and not task.done():
            task.cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as error:
                current_count = owner.cancelling() if owner is not None else 0
                if pending_cancellation or current_count > cancellation_count:
                    pending_cancellation = False
                    cancellation_count = current_count
                    interrupted = error
            except BaseException:
                break

        cleanup_error: BaseException | None = None
        try:
            task.result()
        except BaseException as error:
            cleanup_error = error
        if interrupted is not None:
            raise interrupted
        if timed_out:
            raise ApexTerminalError("clean up private tmux server timed out") from None
        if cleanup_error is not None:
            raise cleanup_error

    async def _cleanup_once(self) -> None:
        self._closed = True
        if not self._server_may_exist:
            return
        command = self._tmux("kill-server")
        try:
            result = await asyncio.wait_for(
                self._environment.exec(
                    command=command, timeout_sec=PREFLIGHT_TIMEOUT_SEC
                ),
                timeout=PREFLIGHT_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            raise ApexTerminalError("clean up private tmux server timed out") from None
        except BaseException:
            raise ApexTerminalError(
                "clean up private tmux server transport execution failed"
            ) from None
        _validate_result(result, "clean up private tmux server")
        if not result.return_code:
            return
        stderr = result.stderr or ""
        missing = "no server running" in stderr.lower()
        if not self._started and missing:
            return
        raise ApexTerminalError("clean up private tmux server failed")

    async def _cleanup_after_primary(self) -> None:
        with contextlib.suppress(BaseException):
            await self._cleanup_copied()

    def _require_active(self) -> None:
        if not self._entered or self._closed:
            raise ApexTerminalError(
                "ApexTerminal must be used inside its active context"
            )

    @staticmethod
    def _validate_command(command: str) -> None:
        if not isinstance(command, str):
            raise TypeError("command must be a string")
        if not command.strip():
            raise ValueError("command must be nonblank")
        if "\x00" in command:
            raise ValueError("command must not contain NUL")
        if len(command.encode("utf-8")) > COMMAND_BYTES:
            raise ValueError("command exceeds 65536 UTF-8 bytes")


def _validate_result(result: Any, operation: str) -> str:
    if result is None:
        raise ApexTerminalError(f"{operation} returned a malformed result")
    stdout = getattr(result, "stdout", None)
    stderr = getattr(result, "stderr", None)
    return_code = getattr(result, "return_code", None)
    if stdout is not None and not isinstance(stdout, str):
        raise ApexTerminalError(f"{operation} returned a malformed result")
    if stderr is not None and not isinstance(stderr, str):
        raise ApexTerminalError(f"{operation} returned a malformed result")
    if isinstance(return_code, bool) or not isinstance(return_code, int):
        raise ApexTerminalError(f"{operation} returned a malformed result")
    return stdout or ""


def _cap_visible_output(output: str) -> str:
    output_bytes = output.encode("utf-8")
    if len(output_bytes) <= VISIBLE_OUTPUT_BYTES:
        return output
    portion_size = VISIBLE_OUTPUT_BYTES // 2
    first = output_bytes[:portion_size].decode("utf-8", errors="ignore")
    last = output_bytes[-portion_size:].decode("utf-8", errors="ignore")
    omitted = len(output_bytes) - len(first.encode()) - len(last.encode())
    marker = (
        f"\n[... output limited to {VISIBLE_OUTPUT_BYTES} bytes; "
        f"{omitted} interior bytes omitted ...]\n"
    )
    return f"{first}{marker}{last}"


def _incremental_suffix(previous: str | None, current: str) -> str | None:
    if previous is None:
        return None
    stripped_previous = previous.strip()
    if stripped_previous not in current:
        return None
    start = current.index(stripped_previous) + len(stripped_previous)
    lines = current[start:].split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    suffix = "\n".join(lines).strip()
    return suffix or None


def _cap_snapshot(snapshot: str) -> str:
    if len(snapshot) <= SNAPSHOT_CHARACTERS:
        return snapshot
    available = SNAPSHOT_CHARACTERS - len(SNAPSHOT_OMISSION)
    first_size = available // 2
    last_size = available - first_size
    return f"{snapshot[:first_size]}{SNAPSHOT_OMISSION}{snapshot[-last_size:]}"
