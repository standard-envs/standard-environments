import asyncio
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from harbor.environments.base import ExecResult
from harbor.models.task.config import MCPServerConfig, TaskOS

from ge_core.benchmark_agents.task_tools import HarborTaskTools, TaskToolError

FIXTURE = Path(__file__).parent / "fixtures" / "task_mcp_server.py"


PYTHON_PROBE = "python3 --version"


class LocalEnvironment:
    """Narrow environment double that executes only the client's fixed commands."""

    os = TaskOS.LINUX

    def __init__(self) -> None:
        self.exec_commands: list[str] = []
        self.uploads: list[tuple[Path, str]] = []
        self.owned_dir: Path | None = None

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        target = self._owned(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target)
        self.uploads.append((Path(source_path), target_path))

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        del cwd, env, user
        self.exec_commands.append(command)
        if command == PYTHON_PROBE:
            return ExecResult(stdout="Python 3\n", stderr="", return_code=0)
        if command.startswith("umask 077 && mkdir "):
            parts = shlex.split(command)
            assert parts[:4] == ["umask", "077", "&&", "mkdir"]
            assert parts[5:7] == ["&&", "chmod"] and parts[7] == "700"
            path = Path(parts[4])
            assert path.parent == Path("/tmp")
            assert path.name.startswith("ge-task-tools-")
            path.mkdir(mode=0o700)
            self.owned_dir = path
            return ExecResult(stdout="", stderr="", return_code=0)
        parts = shlex.split(command)
        if parts[:2] == ["rm", "-f"]:
            assert parts[2] == "--"
            target = self._owned(parts[3])
            assert target != self.owned_dir
            target.unlink(missing_ok=True)
            return ExecResult(stdout="", stderr="", return_code=0)
        if parts[:2] == ["rm", "-rf"]:
            assert parts[2] == "--" and Path(parts[3]) == self.owned_dir
            shutil.rmtree(parts[3], ignore_errors=True)
            return ExecResult(stdout="", stderr="", return_code=0)
        assert parts[0] == "python3"
        helper = self._owned(parts[1])
        translated = [sys.executable, str(helper), *parts[2:]]
        process = await asyncio.create_subprocess_exec(
            *translated,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout_sec
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        return ExecResult(
            stdout=stdout.decode(),
            stderr=stderr.decode(),
            return_code=process.returncode or 0,
        )

    def _owned(self, path: str) -> Path:
        target = Path(path)
        assert self.owned_dir is not None
        assert target == self.owned_dir or self.owned_dir in target.parents
        return target


def server(*args: str, name: str = "task") -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        transport="stdio",
        command=sys.executable,
        args=[str(FIXTURE), *args],
    )


async def _pid_stopped(pid_file: Path) -> bool:
    if not pid_file.exists():
        return True
    return await _pid_is_stopped(int(pid_file.read_text()))


async def _pid_is_stopped(pid: int) -> bool:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.01)
    return False


async def test_tool_session_keeps_state_and_cleans_up(tmp_path):
    pid_file = tmp_path / "pid"
    environment = LocalEnvironment()
    client = HarborTaskTools(environment, [server("--pid-file", str(pid_file))])
    async with client:
        tools = await client.list_tools()
        assert {tool["function"]["name"] for tool in tools} == {
            "increment",
            "read_counter",
        }
        assert tools[0] == {
            "type": "function",
            "function": {
                "name": "increment",
                "description": "Increment the in-memory counter.",
                "parameters": {
                    "type": "object",
                    "properties": {"amount": {"type": "integer"}},
                },
            },
        }
        await client.call_tool("increment", {"amount": 2})
        result = await client.call_tool("read_counter", {})
        assert result["content"] == [{"type": "text", "text": "2"}]
        owned = environment.owned_dir
        assert owned is not None and owned.is_dir()
        assert (owned.stat().st_mode & 0o777) == 0o700
        assert (owned / "tools.sock").stat().st_mode & 0o777 == 0o600
        helper_pid = json.loads((owned / "status.json").read_text())["pid"]
    assert owned is not None and not owned.exists()
    assert await _pid_stopped(pid_file)
    assert await _pid_is_stopped(helper_pid)


async def test_timeout_does_not_replay_and_stops_server(tmp_path):
    pid_file = tmp_path / "pid"
    calls = tmp_path / "calls"
    environment = LocalEnvironment()
    async with HarborTaskTools(
        environment,
        [
            server(
                "--hang-tool",
                "--pid-file",
                str(pid_file),
                "--call-file",
                str(calls),
            )
        ],
        timeout_sec=1,
    ) as client:
        await client.list_tools()
        with pytest.raises(TaskToolError, match="timed out"):
            await client.call_tool("increment", {})
    assert calls.read_text().splitlines() == ["increment"]
    assert await _pid_stopped(pid_file)
