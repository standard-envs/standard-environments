"""Harbor transport for native agents installed in isolated task runtimes.
Subclasses translate inputs/results; upstream code and credentials stay in-task.
"""

import asyncio
import json
import shlex
import tempfile
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.harbor.custom_agents import custom_agent_runtime_identity


def messages_to_atif(messages, *, name, model, revision, session, extra=None):
    """Preserve recorded messages and tool IDs without manufacturing usage."""
    steps: list[dict[str, Any]] = []
    calls: dict[str, dict[str, Any]] = {}

    def content(value):
        return (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        )

    for message in messages:
        role = message.get("role", "system")
        if role == "tool":
            call_id = message.get("tool_call_id")
            owner = calls.get(call_id)
            if owner is None:
                owner = {
                    "step_id": len(steps) + 1,
                    "source": "system",
                    "message": "Native tool observation without a retained call",
                }
                steps.append(owner)
            owner.setdefault("observation", {"results": []})["results"].append(
                {
                    "source_call_id": call_id if call_id in calls else None,
                    "content": content(message.get("content", "")),
                }
            )
            continue
        step = {
            "step_id": len(steps) + 1,
            "source": "agent"
            if role == "assistant"
            else "user"
            if role == "user"
            else "system",
            "message": content(message.get("content") or ""),
        }
        if message.get("reasoning_content"):
            step["reasoning_content"] = content(message["reasoning_content"])
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = None
            call_id = call.get("id")
            if not call_id:
                # Keep malformed native calls as evidence, without invented IDs.
                step.setdefault("extra", {}).setdefault(
                    "unlinked_native_calls", []
                ).append(call)
                continue
            converted = {
                "tool_call_id": call_id,
                "function_name": function.get("name") or "unknown",
                "arguments": arguments if isinstance(arguments, dict) else {},
            }
            if not isinstance(arguments, dict):
                converted["extra"] = {"native_arguments": function.get("arguments")}
            step.setdefault("tool_calls", []).append(converted)
            calls[call_id] = step
        steps.append(step)
    if not steps:
        steps.append(
            {
                "step_id": 1,
                "source": "system",
                "message": "No native messages were returned.",
            }
        )
    return Trajectory.model_validate(
        {
            "schema_version": "ATIF-v1.7",
            "session_id": session,
            "agent": {"name": name, "version": revision, "model_name": model},
            "steps": steps,
            "extra": {"upstream_revision": revision, **(extra or {})},
        }
    ).to_json_dict()


class NativeProcessAgent(BaseAgent):
    RUNTIME_ROOT: ClassVar[str]
    RUNTIME_SOURCE: ClassVar[str]
    RUNTIME_PYTHON: ClassVar[str]
    REVISION: ClassVar[str]
    RUNNER: ClassVar[str]
    ARTIFACTS: tuple[str, ...] = (
        "native.json",
        "native.log",
        "runtime-error.json",
        "runtime.stderr",
    )

    def __init__(self, *args: Any, timeout_sec: int = 10800, **kwargs: Any):
        super().__init__(*args, **kwargs)
        if not self.model_name:
            raise ValueError(f"{self.name()} requires model_name")
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, int)
            or timeout_sec < 1
        ):
            raise ValueError("timeout_sec must be a positive integer")
        self.timeout_sec = timeout_sec
        self._run_id = uuid4().hex
        self._remote_dir = f"{self.environment_logs_dir}/{self.name()}-{self._run_id}"
        self._runner = f"{self._remote_dir}/{self.RUNNER}"

    def version(self) -> str:
        return self.REVISION

    def build_input(self, instruction: str) -> dict[str, Any]:
        raise NotImplementedError

    def runtime_env(self) -> dict[str, str]:
        raise NotImplementedError

    def process_result(self, native: dict[str, Any], context: AgentContext) -> None:
        context.metadata = {
            **(context.metadata or {}),
            "upstream_revision": self.REVISION,
            "native_status": native.get("status"),
            "final_answer": native.get("final_answer"),
        }
        if native.get("final_answer") is not None:
            (self.logs_dir / "final-answer.txt").write_text(str(native["final_answer"]))

    async def setup(self, environment: BaseEnvironment) -> None:
        result = await environment.exec(
            f"test -x {shlex.quote(self.RUNTIME_PYTHON)} && "
            f'test "$(cat {shlex.quote(self.RUNTIME_ROOT + "/REVISION")})" '
            f"= {shlex.quote(self.REVISION)}",
            timeout_sec=30,
        )
        if result.return_code:
            raise RuntimeError(
                f"Pinned {self.name()} runtime is missing; "
                "bake its install recipe into the task image"
            )

    async def _collect(self, environment: BaseEnvironment) -> None:
        for name in self.ARTIFACTS:
            try:
                await environment.download_file(
                    f"{self._remote_dir}/{name}", self.logs_dir / name
                )
            except Exception:
                self.logger.debug("Native artifact %s was unavailable", name)

    async def _stop_and_collect(self, environment: BaseEnvironment) -> None:
        try:
            await environment.exec(
                f"{shlex.quote(self.RUNTIME_PYTHON)} {shlex.quote(self._runner)} "
                f"--cancel {shlex.quote(self._remote_dir)}",
                timeout_sec=15,
            )
        finally:
            await self._collect(environment)

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        context.metadata = {
            **(context.metadata or {}),
            **custom_agent_runtime_identity(self.name()),
        }
        payload = self.build_input(instruction)
        runtime_env = self.runtime_env()  # Validate credentials before uploading input.
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        result = await environment.exec(
            f"mkdir -p {shlex.quote(self._remote_dir)} && "
            f"chmod 700 {shlex.quote(self._remote_dir)}",
            timeout_sec=30,
        )
        if result.return_code:
            raise RuntimeError("Cannot create native agent artifact directory")
        for name in (self.RUNNER, "process_runtime.py"):
            await environment.upload_file(
                Path(__file__).with_name(name), f"{self._remote_dir}/{name}"
            )
        with tempfile.TemporaryDirectory(prefix="ge-native-agent-") as directory:
            path = Path(directory) / "input.json"
            path.write_text(json.dumps(payload))
            await environment.upload_file(path, f"{self._remote_dir}/input.json")
        # The runner sanitizes os.environ before importing upstream code. Secret
        # values are provider exec env fields, never shell arguments or files.
        command = (
            f"{shlex.quote(self.RUNTIME_PYTHON)} {shlex.quote(self._runner)} "
            f"--input {shlex.quote(self._remote_dir + '/input.json')} "
            f"--output-dir {shlex.quote(self._remote_dir)} "
            f"--timeout {self.timeout_sec} "
            f"> {shlex.quote(self._remote_dir + '/runtime.stderr')} 2>&1"
        )
        try:
            result = await environment.exec(
                command,
                env=runtime_env,
                cwd=self.RUNTIME_SOURCE,
                timeout_sec=self.timeout_sec + 20,
            )
        except BaseException:
            cleanup = asyncio.create_task(self._stop_and_collect(environment))
            try:
                await asyncio.wait_for(asyncio.shield(cleanup), timeout=25)
            except BaseException:
                cleanup.cancel()
            raise
        await self._collect(environment)
        path = self.logs_dir / "native.json"
        if not path.is_file():
            raise RuntimeError(
                f"{self.name()} exited {result.return_code} without native.json; "
                "inspect runtime.stderr"
            )
        native = json.loads(path.read_text())
        self.process_result(native, context)
        if native.get("status") == "timeout":
            raise TimeoutError(f"{self.name()} exceeded the outer runtime timeout")
        if result.return_code or native.get("status") != "completed":
            raise RuntimeError(
                f"{self.name()} native status={native.get('status')}, "
                f"exit={result.return_code}"
            )
