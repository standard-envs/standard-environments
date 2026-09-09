"""GE boundary for Handbook's verbatim Harbor OpenHands implementation."""

import asyncio
import json
import shlex
from pathlib import Path
from typing import Any
from uuid import uuid4

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from ge_core.benchmark_agents.vendor.handbook_openhands_agent import (
    FORWARDED_ENV_VARS,
    RUNNER_PATH,
    RUNNER_PYTHON,
    OpenHandsAgent,
)

UPSTREAM_REVISION = "86505865fefe4c0565298ec7380498beb87a9049"


class _CredentialEnvironment:
    """Supply trial credentials without mutating the worker's process env."""

    def __init__(self, environment: BaseEnvironment, credentials: dict[str, str]):
        self._environment = environment
        self._credentials = credentials
        self.pid_file = f"/tmp/ge-handbook-{uuid4().hex}.pid"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._environment, name)

    async def exec(self, command: str, **kwargs: Any) -> Any:
        kwargs["env"] = {
            **{
                key: value
                for key, value in (kwargs.get("env") or {}).items()
                if key not in FORWARDED_ENV_VARS
            },
            **{key: self._credentials.get(key, "") for key in FORWARDED_ENV_VARS},
        }
        # Only the execution command redirects output; setup is only a probe.
        if RUNNER_PATH in command and RUNNER_PYTHON in command and " > " in command:
            grouped = f"echo $$ > {shlex.quote(self.pid_file)}; {command}"
            command = f"setsid sh -c {shlex.quote(grouped)}"
        return await self._environment.exec(command=command, **kwargs)

    async def stop(self) -> None:
        code = (
            "import os,signal,time; from pathlib import Path; "
            f"p=Path({self.pid_file!r}); "
            "pid=int(p.read_text()) if p.exists() else 0; "
            "os.killpg(pid, signal.SIGTERM) "
            "if pid > 1 and os.getpgid(pid) == pid else None"
        )
        await self._environment.exec(
            f"{shlex.quote(RUNNER_PYTHON)} -c {shlex.quote(code)}",
            timeout_sec=15,
        )


class HandbookOpenHandsAgent(OpenHandsAgent):
    # Upstream emits summary JSON + a native text transcript, not full ATIF.
    # Advertising complete trajectory support would misrepresent that evidence.
    SUPPORTS_ATIF = False

    @staticmethod
    def name() -> str:
        return "handbook-openhands"

    def version(self) -> str:
        return UPSTREAM_REVISION

    async def setup(self, environment: BaseEnvironment) -> None:
        if str(self.environment_logs_dir) != "/logs/agent":
            raise ValueError("Handbook's upstream adapter requires /logs/agent")
        system_prompt = Path(environment.environment_dir).parent / "system_prompt.md"
        if not system_prompt.is_file():
            raise ValueError("Handbook tasks require a sibling system_prompt.md")
        probe = await environment.exec(
            "test -x /app/scripts/start.sh && command -v setsid >/dev/null && "
            'test "$(cat /app/openhands-runner/GE_REVISION)" = '
            f"{UPSTREAM_REVISION}",
            timeout_sec=15,
        )
        if probe.return_code:
            raise RuntimeError(
                "Handbook requires its single-container MCP proxy and pinned "
                "OpenHands runner; build install_handbook.sh into the task image"
            )
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        await super().setup(environment)

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        from ge_core.harbor.custom_agents import custom_agent_runtime_identity

        runtime_identity = custom_agent_runtime_identity(self.name())
        context.metadata = {
            **(context.metadata or {}),
            **runtime_identity,
        }
        credentials = {
            key: value
            for key, value in self.extra_env.items()
            if key in (*FORWARDED_ENV_VARS, "OPENAI_API_BASE")
        }
        # GE's OpenAI API base spelling maps to the native runner's spelling.
        if "OPENAI_API_BASE" in credentials:
            credentials.setdefault("OPENAI_BASE_URL", credentials["OPENAI_API_BASE"])
        wrapped = _CredentialEnvironment(environment, credentials)
        try:
            await super().run(instruction, wrapped, context)
        except BaseException:
            cleanup = asyncio.create_task(self._stop_and_collect(wrapped))
            try:
                await asyncio.wait_for(asyncio.shield(cleanup), timeout=25)
            except BaseException:
                cleanup.cancel()
            raise
        finally:
            context.metadata = {
                **(context.metadata or {}),
                **runtime_identity,
                "upstream_revision": UPSTREAM_REVISION,
                "native_trajectory_format": "handbook-summary",
            }
            trajectory = self.logs_dir / "trajectory.json"
            if trajectory.is_file():
                native = json.loads(trajectory.read_text())
                if native.get("final_output"):
                    (self.logs_dir / "final-answer.txt").write_text(
                        native["final_output"]
                    )

    async def _stop_and_collect(self, environment: _CredentialEnvironment) -> None:
        try:
            await environment.stop()
        finally:
            for filename in ("trajectory.json", "run-openhands.log", "mcp-proxy.log"):
                await self._download_quiet(
                    environment, f"/logs/agent/{filename}", filename
                )
