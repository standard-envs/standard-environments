"""Direct Harbor port of Archipelago's Apache-2.0 default Loop strategy.
See ``PORTS.md`` for source attribution and intentional Harbor adaptations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.exec_env import task_exec_scope
from ge_core.benchmark_agents.mcp_messages import mcp_result_messages
from ge_core.benchmark_agents.model import (
    DIRECT_MODEL_CONNECTION,
    Usage,
    completion_options,
    scoped_model_kwargs,
)
from ge_core.benchmark_agents.task_tools import HarborTaskTools
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"

EXEC_COMMAND_TOOL = {
    "type": "function",
    "function": {
        "name": "exec_command",
        "description": "Execute a shell command in the Harbor task environment.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": ["string", "null"]},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}


class ArchipelagoLoopAgent(BaseAgent):
    """Run Archipelago's ordered loop through Harbor shell or task-MCP tools."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    # TODO: Expose agent_config_values overrides in the GUI alongside these defaults.
    CONFIG_DEFAULTS: dict[str, int] = {
        "max_steps": 100,
        "timeout": 10800,
        "llm_response_timeout": 600,
        "tool_call_timeout": 60,
    }
    POSITIVE_INTEGER_CONFIGS = {"max_steps"}

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        logger: logging.Logger | None = None,
        mcp_servers: list[MCPServerConfig] | None = None,
        skills_dir: str | None = None,
        *,
        system_prompt: str | None = None,
        agent_config_values: dict[str, Any] | None = None,
        orchestrator_extra_args: dict[str, Any] | None = None,
        extra_env: dict[str, str] | None = None,
        load_trajectory: str | Path | None = None,
        environment_logs_dir: PurePosixPath | None = None,
        **kwargs: Any,
    ) -> None:
        unsupported_kwargs = sorted(kwargs)
        if unsupported_kwargs:
            raise ValueError(
                "Unsupported Archipelago Loop option(s): "
                + ", ".join(unsupported_kwargs)
            )
        if load_trajectory is not None:
            raise ValueError("Archipelago Loop does not support trajectory resume")
        super().__init__(
            logs_dir,
            model_name,
            logger,
            mcp_servers,
            skills_dir,
            extra_env=extra_env,
            load_trajectory=None,
            environment_logs_dir=environment_logs_dir,
        )
        if not self.model_name:
            raise ValueError("Archipelago Loop requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        self.agent_config_values = self._validate_config(agent_config_values)
        self.orchestrator_extra_args = completion_options(orchestrator_extra_args)
        self.max_steps = int(self.agent_config_values["max_steps"])
        self.timeout = self.agent_config_values["timeout"]
        self.llm_response_timeout = self.agent_config_values["llm_response_timeout"]
        self.tool_call_timeout = self.agent_config_values["tool_call_timeout"]

    @classmethod
    def _validate_config(cls, values: dict[str, Any] | None) -> dict[str, int | float]:
        if values is not None and not isinstance(values, dict):
            raise TypeError("agent_config_values must be a dictionary or None")
        configured = dict(values or {})
        unsupported = sorted(set(configured) - set(cls.CONFIG_DEFAULTS))
        if unsupported:
            raise ValueError(
                "Unsupported agent_config_values: " + ", ".join(unsupported)
            )
        result: dict[str, int | float] = dict(cls.CONFIG_DEFAULTS)
        for name, value in configured.items():
            if name in cls.POSITIVE_INTEGER_CONFIGS:
                if type(value) is not int or value < 1:
                    raise ValueError(f"{name} must be a positive integer")
            elif (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive finite number")
            result[name] = value
        return result

    @staticmethod
    def name() -> str:
        return "archipelago-loop"

    def version(self) -> str:
        return UPSTREAM_REVISION

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

    def _model_kwargs(self) -> dict[str, Any]:
        return scoped_model_kwargs(self.model_name, self.extra_env)

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        messages: list[dict[str, Any]] = []
        if self.system_prompt is not None:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": instruction})
        usage = Usage()
        artifact_session = uuid4().hex
        tool_definitions: list[dict[str, Any]] | None = None
        capture = None
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": (
                "harbor-task-mcp-stdio"
                if self.mcp_servers
                else "harbor-environment-exec"
            ),
        }

        try:
            capture = begin_direct_port_source(type(self), context)
            with task_exec_scope(environment, self.extra_env):
                async with asyncio.timeout(self.timeout):
                    if self.mcp_servers:
                        async with HarborTaskTools(
                            environment,
                            self.mcp_servers,
                            timeout_sec=self.tool_call_timeout,
                        ) as task_tools:
                            tool_definitions = await task_tools.list_tools()
                            if not tool_definitions:
                                raise RuntimeError(
                                    "Loop received an empty MCP tool catalog"
                                )
                            await self._run_loop(
                                messages,
                                usage,
                                environment,
                                tool_definitions,
                                task_tools,
                            )
                    else:
                        tool_definitions = [EXEC_COMMAND_TOOL]
                        await self._run_loop(
                            messages, usage, environment, tool_definitions, None
                        )
        except asyncio.CancelledError as error:
            finish_direct_port_source(capture, context, primary_error=error)
            usage.populate_context(context)
            self._write_failure_artifacts(
                error,
                messages,
                "cancelled",
                usage.as_dict(),
                artifact_session,
                tool_definitions,
            )
            raise
        except TimeoutError as error:
            finish_direct_port_source(capture, context, primary_error=error)
            usage.populate_context(context)
            self._write_failure_artifacts(
                error,
                messages,
                "error",
                usage.as_dict(),
                artifact_session,
                tool_definitions,
            )
            raise
        except Exception as error:
            finish_direct_port_source(capture, context, primary_error=error)
            usage.populate_context(context)
            self._write_failure_artifacts(
                error,
                messages,
                "failed",
                usage.as_dict(),
                artifact_session,
                tool_definitions,
            )
            raise

        try:
            usage.populate_context(context)
            self._write_transcript(
                messages,
                "completed",
                usage.as_dict(),
                artifact_session,
                tool_definitions,
            )
        except Exception as error:
            finish_direct_port_source(capture, context, primary_error=error)
            raise
        try:
            finish_direct_port_source(capture, context)
        except DirectPortSourceError as error:
            self._write_failure_artifacts(
                error,
                messages,
                "failed",
                usage.as_dict(),
                artifact_session,
                tool_definitions,
            )
            raise

    async def _run_loop(
        self,
        messages: list[dict[str, Any]],
        usage: Usage,
        environment: BaseEnvironment,
        tools: list[dict[str, Any]],
        task_tools: HarborTaskTools | None,
    ) -> None:
        advertised_names = {
            function["name"]
            for tool in tools
            if isinstance(tool, dict)
            and isinstance((function := tool.get("function")), dict)
            and isinstance(function.get("name"), str)
        }
        for _ in range(self.max_steps):
            model_kwargs = self._model_kwargs()
            usage.begin_call()
            try:
                response = await litellm.acompletion(
                    model=self.model_name,
                    messages=messages,
                    tools=tools,
                    timeout=self.llm_response_timeout,
                    num_retries=0,
                    **model_kwargs,
                    **self.orchestrator_extra_args,
                )
            except LiteLLMTimeout:
                continue

            usage.record(response)
            if not getattr(response, "choices", None):
                messages.append({"role": "user", "content": "continue"})
                continue

            response_message = response.choices[0].message.model_dump(exclude_none=True)
            messages.append(response_message)
            tool_calls = response_message.get("tool_calls") or []
            if not tool_calls:
                content = response_message.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise RuntimeError(
                        "Archipelago Loop requires a nonempty final answer"
                    )
                return
            deferred_images: list[dict[str, Any]] = []
            try:
                for call in tool_calls:
                    deferred_images.extend(
                        await self._execute_tool(
                            call,
                            messages,
                            environment,
                            task_tools,
                            advertised_names,
                        )
                    )
            finally:
                messages.extend(deferred_images)

        raise RuntimeError("Archipelago Loop exhausted its step limit")

    async def _execute_tool(
        self,
        call: dict[str, Any],
        messages: list[dict[str, Any]],
        environment: BaseEnvironment,
        task_tools: HarborTaskTools | None,
        advertised_names: set[str],
    ) -> list[dict[str, Any]]:
        function = call.get("function") or {}
        name = function.get("name")
        if not isinstance(name, str) or name not in advertised_names:
            self._append_tool_error(call, messages, f"Unsupported tool: {name!r}")
            return []
        try:
            arguments = json.loads(function.get("arguments", ""))
        except (TypeError, json.JSONDecodeError):
            self._append_tool_error(
                call, messages, "Tool arguments must be a valid JSON object"
            )
            return []
        if not isinstance(arguments, dict):
            self._append_tool_error(
                call, messages, "Tool arguments must be a valid JSON object"
            )
            return []
        if task_tools is not None:
            result = await task_tools.call_tool(name, arguments)
            immediate, deferred = mcp_result_messages(
                result, cast(str, call.get("id")), name, self.model_name
            )
            messages.extend(
                self._transform_tool_message(message) for message in immediate
            )
            return [self._transform_tool_message(message) for message in deferred]
        if set(arguments) - {"command", "cwd"}:
            self._append_tool_error(call, messages, "Unsupported exec_command argument")
            return []
        command = arguments.get("command")
        cwd = arguments.get("cwd")
        if (
            not isinstance(command, str)
            or not command
            or (cwd is not None and not isinstance(cwd, str))
        ):
            self._append_tool_error(
                call, messages, "exec_command requires string command and optional cwd"
            )
            return []

        result = await environment.exec(
            command=command,
            cwd=cwd,
            timeout_sec=self.tool_call_timeout,
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.get("id"),
                "name": name,
                "content": json.dumps(
                    {
                        "stdout": self._transform_tool_text(result.stdout),
                        "stderr": self._transform_tool_text(result.stderr),
                        "return_code": result.return_code,
                    }
                ),
            }
        )
        return []

    def _append_tool_error(
        self, call: dict[str, Any], messages: list[dict[str, Any]], error: str
    ) -> None:
        function = call.get("function") or {}
        messages.append(
            self._transform_tool_message(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id"),
                    "name": function.get("name"),
                    "content": json.dumps({"type": "tool_error", "error": error[:256]}),
                }
            )
        )

    def _transform_tool_message(self, message: dict[str, Any]) -> dict[str, Any]:
        return message

    def _transform_tool_text(self, text: str) -> str:
        return text

    def _write_transcript(
        self,
        messages: list[dict[str, Any]],
        status: str,
        usage: dict[str, Any],
        session: str,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> None:
        write_port_artifacts(
            self.logs_dir,
            messages=messages,
            name=self.name(),
            model=self.model_name,
            revision=UPSTREAM_REVISION,
            session=session,
            status=status,
            usage=usage,
            extra_env=self.extra_env,
            tool_definitions=tool_definitions,
        )

    def _write_failure_artifacts(
        self,
        error: BaseException,
        messages: list[dict[str, Any]],
        status: str,
        usage: dict[str, Any],
        session: str,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> None:
        try:
            self._write_transcript(messages, status, usage, session, tool_definitions)
        except Exception as artifact_error:
            error.add_note(f"Artifact persistence also failed: {artifact_error!r}")
            raise error from artifact_error
