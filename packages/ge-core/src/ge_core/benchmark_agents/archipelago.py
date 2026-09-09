"""Run pinned Archipelago implementations inside the Harbor task environment.
Upstream owns the loop; bake the runtime with ``install_archipelago.sh``.
"""

import asyncio
import json
import math
import shlex
import tempfile
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories.trajectory import Trajectory

from .archipelago_delivery import validate_final_answer_path
from .archipelago_recovery import recovery_summary, validate_recovery

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
RUNTIME_ROOT = "/opt/ge-agents/archipelago"
RUNTIME_PYTHON = f"{RUNTIME_ROOT}/source/agents/.venv/bin/python"
RUNTIME_SOURCE = f"{RUNTIME_ROOT}/source/agents"
RUNTIME_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_API_BASE",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_API_BASE",
    "ANTHROPIC_BASE_URL",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "LITELLM_PROXY_API_BASE",
    "LITELLM_PROXY_API_KEY",
    "GE_ARCHIPELAGO_MCP_AUTH_TOKEN",
    "GE_ARCHIPELAGO_MCP_ACTOR_ID",
)


def _content(value: Any) -> str:
    # Preserve native multimodal blocks losslessly as JSON; native.json retains
    # provider types which are not necessarily valid ATIF ContentPart objects.
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False)
        if value is not None
        else ""
    )


def native_to_atif(
    native: dict[str, Any], name: str, model: str, session: str
) -> dict[str, Any]:
    """Convert native messages without inventing tool outcomes or usage."""
    steps: list[dict[str, Any]] = []
    owners: dict[str, dict[str, Any]] = {}
    for message in native.get("messages", []):
        role = message.get("role", "system")
        if role == "tool":
            call_id = message.get("tool_call_id")
            owner = owners.get(call_id)
            result = {
                "source_call_id": call_id if owner else None,
                "content": _content(message.get("content")),
            }
            if owner is None:
                # Compaction can discard a call while retaining its result.
                owner = {
                    "step_id": len(steps) + 1,
                    "source": "system",
                    "message": "Retained native tool observation",
                    "extra": {"native_tool_message": message},
                }
                steps.append(owner)
            owner.setdefault("observation", {"results": []})["results"].append(result)
            continue
        step: dict[str, Any] = {
            "step_id": len(steps) + 1,
            "source": "agent"
            if role == "assistant"
            else "user"
            if role == "user"
            else "system",
            "message": _content(message.get("content")),
        }
        if role == "assistant":
            if message.get("reasoning_content"):
                step["reasoning_content"] = _content(message["reasoning_content"])
            for index, call in enumerate(message.get("tool_calls") or []):
                function = call.get("function") or {}
                raw = function.get("arguments", {})
                try:
                    arguments = json.loads(raw) if isinstance(raw, str) else raw
                except (ValueError, TypeError):
                    arguments = None
                converted: dict[str, Any] = {
                    "tool_call_id": call.get("id") or f"native-{len(steps)}-{index}",
                    "function_name": function.get("name") or "unknown",
                    "arguments": arguments if isinstance(arguments, dict) else {},
                }
                if not isinstance(arguments, dict):
                    converted["extra"] = {"raw_arguments": raw}
                step.setdefault("tool_calls", []).append(converted)
                owners[converted["tool_call_id"]] = step
        steps.append(step)
    if not steps:
        steps = [
            {
                "step_id": 1,
                "source": "system",
                "message": "Native runtime returned no messages.",
            }
        ]
    result = {
        "schema_version": "ATIF-v1.7",
        "session_id": session,
        "agent": {"name": name, "version": UPSTREAM_REVISION, "model_name": model},
        "steps": steps,
        "extra": {
            "native_status": native.get("status"),
            "runtime_status": native.get("runtime_status"),
            "answer_delivery": native.get("answer_delivery"),
            "recovery": recovery_summary(native),
            "native_usage": native.get("usage"),
            "native_artifact": "native.json",
            "upstream_revision": UPSTREAM_REVISION,
        },
    }
    return Trajectory.model_validate(result).to_json_dict()


class _ArchipelagoAgent(BaseAgent):
    SUPPORTS_ATIF = True
    VARIANT: ClassVar[str]
    REQUIRES_GATEWAY: ClassVar[bool] = True

    def __init__(
        self,
        *args: Any,
        agent_config_values: dict[str, Any] | None = None,
        orchestrator_extra_args: dict[str, Any] | None = None,
        system_prompt: str | None = None,
        mcp_gateway_url: str | None = None,
        timeout_sec: int = 10800,
        tool_call_recovery: bool = False,
        final_answer_path: str | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        if not self.model_name:
            raise ValueError("Archipelago requires model_name")
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, int)
            or timeout_sec < 1
        ):
            raise ValueError("timeout_sec must be a positive integer")
        self.timeout_sec = timeout_sec
        validate_final_answer_path(final_answer_path)
        self.final_answer_path = final_answer_path
        self.agent_config_values = dict(agent_config_values or {})
        validate_recovery(
            tool_call_recovery, self.VARIANT, self.model_name, self.agent_config_values
        )
        self.tool_call_recovery = tool_call_recovery
        self.orchestrator_extra_args = dict(orchestrator_extra_args or {})
        for key in ("api_key", "api_base", "base_url", "extra_headers", "headers"):
            if key in self.orchestrator_extra_args:
                raise ValueError(
                    "Supply model connection credentials and URLs using extra_env, "
                    f"not orchestrator_extra_args.{key}"
                )
        self.system_prompt = system_prompt
        self.mcp_gateway_url = mcp_gateway_url
        self._run_id = uuid4().hex
        self._remote_dir = f"{self.environment_logs_dir}/archipelago-{self._run_id}"
        self._runner = f"{self._remote_dir}/archipelago_runner.py"

    def version(self) -> str:
        return UPSTREAM_REVISION

    def build_input(self, instruction: str) -> dict[str, Any]:
        gateway = self.mcp_gateway_url or self.extra_env.get(
            "GE_ARCHIPELAGO_MCP_GATEWAY_URL"
        )
        if not gateway and self.mcp_servers:
            if len(self.mcp_servers) != 1:
                raise ValueError(
                    "Archipelago requires exactly one multiplexed "
                    "streamable-http gateway"
                )
            server = self.mcp_servers[0]
            if server.transport != "streamable-http":
                raise ValueError(
                    "Archipelago requires a streamable-http gateway; "
                    "stdio/SSE must be bridged by the environment"
                )
            gateway = server.url
        if self.REQUIRES_GATEWAY and not gateway:
            raise ValueError("Archipelago requires a streamable-http MCP gateway")
        messages = []
        if self.system_prompt is not None:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": instruction})
        return {
            "trajectory_id": str(self.context_id or self._run_id),
            "tool_call_recovery": self.tool_call_recovery,
            "final_answer_path": self.final_answer_path,
            "initial_messages": messages,
            "mcp_gateway_url": gateway,
            "mcp_gateway_auth_token": None,
            "orchestrator_model": self.model_name,
            "orchestrator_extra_args": self.orchestrator_extra_args,
            "agent_config_values": self.agent_config_values,
        }

    async def setup(self, environment: BaseEnvironment) -> None:
        # Never install the upstream dependency tree into the worker, or mutate
        # a task's interpreter at launch. Image builders run the shipped recipe.
        result = await environment.exec(
            f"test -x {shlex.quote(RUNTIME_PYTHON)} && "
            f'test "$(cat {RUNTIME_ROOT}/REVISION)" = {UPSTREAM_REVISION}',
            timeout_sec=30,
        )
        if result.return_code:
            raise RuntimeError(
                "Pinned Archipelago runtime is missing: bake "
                "benchmark_agents/install_archipelago.sh into the task image"
            )

    def _runtime_env(self) -> dict[str, str]:
        # Only scoped credentials cross this boundary. Clear absent keys so
        # the task image cannot supply an accidental ambient fallback.
        result = {name: self.extra_env.get(name, "") for name in RUNTIME_ENV_KEYS}
        # Use upstream's explicit proxy route when Harbor supplies OpenAI
        # compatible credentials. It applies to both completions and Responses.
        base = result.get("OPENAI_API_BASE") or result.get("OPENAI_BASE_URL")
        if base and result.get("OPENAI_API_KEY"):
            if not result["LITELLM_PROXY_API_BASE"]:
                result["LITELLM_PROXY_API_BASE"] = base
            if not result["LITELLM_PROXY_API_KEY"]:
                result["LITELLM_PROXY_API_KEY"] = result["OPENAI_API_KEY"]
        result["PYTHONPATH"] = RUNTIME_SOURCE
        return result

    async def _collect(self, environment: BaseEnvironment) -> None:
        for name in (
            "native.json",
            "native.log",
            "runtime-error.json",
            "runtime.stderr",
        ):
            try:
                await environment.download_file(
                    f"{self._remote_dir}/{name}", self.logs_dir / name
                )
            except Exception:
                self.logger.debug("Native artifact %s was unavailable", name)

    async def _stop_and_collect(self, environment: BaseEnvironment) -> None:
        try:
            await environment.exec(
                f"{shlex.quote(RUNTIME_PYTHON)} {shlex.quote(self._runner)} "
                f"--cancel {shlex.quote(self._remote_dir)}",
                timeout_sec=15,
            )
        finally:
            await self._collect(environment)

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        from ge_core.harbor.custom_agents import custom_agent_runtime_identity

        context.metadata = {
            **(context.metadata or {}),
            **custom_agent_runtime_identity(self.name()),
        }
        payload = self.build_input(instruction)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        result = await environment.exec(
            f"mkdir -p {shlex.quote(self._remote_dir)} && "
            f"chmod 700 {shlex.quote(self._remote_dir)}",
            timeout_sec=30,
        )
        if result.return_code:
            raise RuntimeError("Cannot create Archipelago artifact directory")
        await environment.upload_file(
            Path(__file__).with_name("archipelago_runner.py"), self._runner
        )
        await environment.upload_file(
            Path(__file__).with_name("process_runtime.py"),
            f"{self._remote_dir}/process_runtime.py",
        )
        await environment.upload_file(
            Path(__file__).with_name("archipelago_recovery.py"),
            f"{self._remote_dir}/archipelago_recovery.py",
        )
        await environment.upload_file(
            Path(__file__).with_name("archipelago_delivery.py"),
            f"{self._remote_dir}/archipelago_delivery.py",
        )
        with tempfile.TemporaryDirectory(prefix="ge-archipelago-") as temporary:
            input_path = Path(temporary) / "input.json"
            input_path.write_text(json.dumps(payload))
            await environment.upload_file(input_path, f"{self._remote_dir}/input.json")
        command = (
            f"{shlex.quote(RUNTIME_PYTHON)} {shlex.quote(self._runner)} "
            f"--variant {shlex.quote(self.VARIANT)} "
            f"--input {shlex.quote(self._remote_dir + '/input.json')} "
            f"--output-dir {shlex.quote(self._remote_dir)} "
            f"--timeout {self.timeout_sec} "
            f"> {shlex.quote(self._remote_dir + '/runtime.stderr')} 2>&1"
        )
        try:
            result = await environment.exec(
                command,
                env=self._runtime_env(),
                cwd=RUNTIME_SOURCE,
                timeout_sec=self.timeout_sec + 20,
            )
        except BaseException:
            # Provider exec cancellation does not necessarily stop its remote
            # process. The runner owns a separate process group for cleanup.
            cleanup = asyncio.create_task(self._stop_and_collect(environment))
            try:
                await asyncio.wait_for(asyncio.shield(cleanup), timeout=25)
            except BaseException:
                cleanup.cancel()
            raise
        await self._collect(environment)
        native_path = self.logs_dir / "native.json"
        if not native_path.is_file():
            raise RuntimeError(
                f"Archipelago runtime exited {result.return_code} without native.json; "
                "inspect runtime.stderr/runtime-error.json"
            )
        native = json.loads(native_path.read_text())
        usage = native.get("usage") or {}
        recovery = recovery_summary(native)
        for source, target in (
            ("prompt_tokens", "n_input_tokens"),
            ("completion_tokens", "n_output_tokens"),
            ("cached_tokens", "n_cache_tokens"),
        ):
            value = usage.get(source)
            if recovery and recovery["discarded_response_count"]:
                discarded = recovery["discarded_usage"].get(source)
                value = (
                    value + discarded
                    if type(value) is int and type(discarded) is int
                    else None
                )
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                setattr(context, target, value)
        costs = [call.get("cost_usd") for call in usage.get("call_log", [])]
        if costs and all(
            isinstance(cost, (int, float)) and math.isfinite(cost) and cost >= 0
            for cost in costs
        ):
            context.cost_usd = sum(costs)
        if recovery and recovery["discarded_response_count"]:
            context.cost_usd = None
        context.metadata = {
            **(context.metadata or {}),
            "upstream_revision": UPSTREAM_REVISION,
            "native_status": native.get("status"),
            "runtime_status": native.get("runtime_status"),
            "recovery": recovery,
            "final_answer": native.get("final_answer"),
            "answer_delivery": native.get("answer_delivery"),
        }
        trajectory = native_to_atif(
            native, self.name(), self.model_name or "", payload["trajectory_id"]
        )
        (self.logs_dir / "trajectory.json").write_text(json.dumps(trajectory, indent=2))
        if native.get("final_answer") is not None:
            (self.logs_dir / "final-answer.txt").write_text(str(native["final_answer"]))
        if native.get("runtime_status") == "timeout":
            raise TimeoutError("Archipelago exceeded the outer runtime timeout")
        if native.get("runtime_status") == "incomplete":
            raise RuntimeError("Archipelago returned an incomplete terminal response")
        if native.get("runtime_status") == "delivery_error":
            raise RuntimeError("Archipelago final answer delivery failed")
        if result.return_code or native.get("status") != "completed":
            raise RuntimeError(
                f"Archipelago native run status={native.get('status')}, "
                f"exit={result.return_code}"
            )


class ArchipelagoLoopAgent(_ArchipelagoAgent):
    VARIANT = "loop_agent"

    @staticmethod
    def name() -> str:
        return "archipelago-loop"


class ArchipelagoTruncatedToolsAgent(_ArchipelagoAgent):
    VARIANT = "loop_truncated_tools_agent"

    @staticmethod
    def name() -> str:
        return "archipelago-loop-truncated-tools"


class ArchipelagoReactToolbeltAgent(_ArchipelagoAgent):
    VARIANT = "react_toolbelt_agent"

    @staticmethod
    def name() -> str:
        return "archipelago-react-toolbelt"


class ArchipelagoSingleshotAgent(_ArchipelagoAgent):
    VARIANT = "singleshot_agent"
    REQUIRES_GATEWAY = False

    @staticmethod
    def name() -> str:
        return "archipelago-singleshot"


class ArchipelagoResponsesAgent(_ArchipelagoAgent):
    VARIANT = "responses_agent"
    REQUIRES_GATEWAY = False

    @staticmethod
    def name() -> str:
        return "archipelago-responses"
