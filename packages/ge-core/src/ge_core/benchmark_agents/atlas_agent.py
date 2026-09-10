"""Direct Harbor port of Scale MCP Atlas's MIT-licensed reference policy.
See ``PORTS.md`` for pinned-source attribution and Harbor adaptations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from copy import deepcopy
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig

from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.atlas_messages import (
    cap_tool_content,
    compact_messages,
    request_messages,
    request_tools,
)
from ge_core.benchmark_agents.atlas_retry import atlas_completion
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

UPSTREAM_REVISION = "f24ba3fb0bfa484c86acb28431fad6d7282455f9"


class AtlasAgent(BaseAgent):
    """Run the MCP Atlas reference loop through Harbor task MCP."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, Any] = {
        "max_turns": 256,
        "max_tool_calls": 100,
        "timeout": 10800,
        "llm_response_timeout": 600,
        "tool_call_timeout": 60,
        "tool_output_cap": None,
        "context_window_management": None,
    }
    INTEGER_CONFIGS = {"max_turns", "max_tool_calls"}
    NUMBER_CONFIGS = {"timeout", "llm_response_timeout", "tool_call_timeout"}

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
        unsupported = sorted(kwargs)
        if unsupported:
            raise ValueError("Unsupported Atlas option(s): " + ", ".join(unsupported))
        if load_trajectory is not None:
            raise ValueError("MCP Atlas does not support trajectory resume")
        super().__init__(
            logs_dir,
            model_name,
            logger,
            mcp_servers,
            skills_dir,
            extra_env=extra_env,
            load_trajectory=load_trajectory,
            environment_logs_dir=environment_logs_dir,
        )
        if not self.model_name:
            raise ValueError("MCP Atlas requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        self.agent_config_values = self._validate_config(agent_config_values)
        self.orchestrator_extra_args = completion_options(orchestrator_extra_args)
        self.max_turns = cast(int, self.agent_config_values["max_turns"])
        self.max_tool_calls = cast(int, self.agent_config_values["max_tool_calls"])
        self.timeout = cast(float, self.agent_config_values["timeout"])
        self.llm_response_timeout = cast(
            float, self.agent_config_values["llm_response_timeout"]
        )
        self.tool_call_timeout = cast(
            float, self.agent_config_values["tool_call_timeout"]
        )
        self.tool_output_cap = cast(
            int | None, self.agent_config_values["tool_output_cap"]
        )
        self.context_window_management = cast(
            str | None, self.agent_config_values["context_window_management"]
        )

    @classmethod
    def _validate_config(cls, values: dict[str, Any] | None) -> dict[str, Any]:
        if values is not None and not isinstance(values, dict):
            raise TypeError("agent_config_values must be a dictionary or None")
        configured = dict(values or {})
        unsupported = sorted(set(configured) - set(cls.CONFIG_DEFAULTS))
        if unsupported:
            raise ValueError(
                "Unsupported agent_config_values: " + ", ".join(unsupported)
            )
        result = dict(cls.CONFIG_DEFAULTS)
        for name in cls.INTEGER_CONFIGS:
            if name not in configured:
                continue
            value = configured[name]
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
            result[name] = value
        for name in cls.NUMBER_CONFIGS:
            if name not in configured:
                continue
            value = configured[name]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive finite number")
            result[name] = value
        if "tool_output_cap" in configured:
            cap = configured["tool_output_cap"]
            if cap is not None and (type(cap) is not int or cap < 1):
                raise ValueError("tool_output_cap must be a positive integer or None")
            result["tool_output_cap"] = cap
        if "context_window_management" in configured:
            management = configured["context_window_management"]
            if management not in (None, "compact"):
                raise ValueError("context_window_management must be None or 'compact'")
            result["context_window_management"] = management
        return result

    @staticmethod
    def name() -> str:
        return "mcp-atlas-reference"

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
        attempted_tool_calls = [0]
        decision_count = [0]
        session = uuid4().hex
        catalog: list[dict[str, Any]] | None = None
        status = "failed"
        primary: BaseException | None = None
        capture = None
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": "harbor-task-mcp-stdio",
            "attempted_tool_calls": 0,
            "decision_count": 0,
        }

        try:
            capture = begin_direct_port_source(type(self), context)
            if not self.mcp_servers:
                raise ValueError("MCP Atlas requires MCP definitions")
            with task_exec_scope(environment, self.extra_env):
                async with asyncio.timeout(self.timeout):
                    async with HarborTaskTools(
                        environment,
                        self.mcp_servers,
                        timeout_sec=self.tool_call_timeout,
                    ) as client:
                        catalog = await client.list_tools()
                        if not catalog:
                            raise RuntimeError(
                                "MCP Atlas received an empty MCP catalog"
                            )
                        await self._run_policy(
                            client,
                            catalog,
                            messages,
                            usage,
                            attempted_tool_calls,
                            decision_count,
                        )
            status = "completed"
        except asyncio.CancelledError as error:
            status = "cancelled"
            primary = error
            raise
        except TimeoutError as error:
            status = "error"
            primary = error
            raise
        except BaseException as error:
            primary = error
            raise
        finally:
            usage.populate_context(context)
            context.metadata["attempted_tool_calls"] = attempted_tool_calls[0]
            context.metadata["decision_count"] = decision_count[0]
            usage_values = {
                **usage.as_dict(),
                "attempted_tool_calls": attempted_tool_calls[0],
                "decision_count": decision_count[0],
            }

            def persist_status(value: str) -> None:
                write_port_artifacts(
                    self.logs_dir,
                    messages=messages,
                    name=self.name(),
                    model=self.model_name,
                    revision=UPSTREAM_REVISION,
                    session=session,
                    status=value,
                    usage=usage_values,
                    extra_env=self.extra_env,
                    tool_definitions=catalog,
                )

            if primary is not None:
                finish_direct_port_source(capture, context, primary_error=primary)
            try:
                persist_status(status)
            except Exception as artifact_error:
                if primary is not None:
                    primary.add_note(
                        f"Artifact persistence also failed: {artifact_error!r}"
                    )
                    raise primary from artifact_error
                finish_direct_port_source(
                    capture, context, primary_error=artifact_error
                )
                raise
            if primary is None:
                try:
                    finish_direct_port_source(capture, context)
                except DirectPortSourceError as source_error:
                    try:
                        persist_status("failed")
                    except Exception as artifact_error:
                        source_error.add_note(
                            f"Artifact persistence also failed: {artifact_error!r}"
                        )
                        raise source_error from artifact_error
                    raise

    async def _run_policy(
        self,
        client: HarborTaskTools,
        catalog: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        usage: Usage,
        attempted_tool_calls: list[int],
        decision_count: list[int],
    ) -> None:
        advertised_names = {
            function["name"]
            for tool in catalog
            if isinstance(tool, dict)
            and isinstance((function := tool.get("function")), dict)
            and isinstance(function.get("name"), str)
        }
        for turn in range(self.max_turns):
            if attempted_tool_calls[0] >= self.max_tool_calls:
                raise RuntimeError("MCP Atlas exhausted its tool call limit")
            active = (
                compact_messages(messages, turn)
                if self.context_window_management == "compact"
                else messages
            )
            request_history = request_messages(active, self.model_name)
            transformed_tools = request_tools(catalog, self.model_name)
            model_kwargs = self._model_kwargs()
            decision_count[0] += 1
            response = await atlas_completion(
                partial(
                    self._request_once,
                    request_history,
                    transformed_tools,
                    model_kwargs,
                    usage,
                )
            )
            response_message = self._assistant_message(response)
            messages.append(response_message)
            tool_calls = response_message.get("tool_calls")
            if tool_calls is None or tool_calls == []:
                content = response_message.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise RuntimeError("MCP Atlas requires a nonempty final answer")
                return
            if not isinstance(tool_calls, list):
                raise RuntimeError("MCP Atlas tool calls must be a list")
            await self._handle_calls(
                client,
                tool_calls,
                advertised_names,
                messages,
                attempted_tool_calls,
            )
        raise RuntimeError("MCP Atlas exhausted its turn limit")

    async def _request_once(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model_kwargs: dict[str, Any],
        usage: Usage,
    ) -> Any:
        usage.begin_call()
        response = await litellm.acompletion(
            model=self.model_name,
            messages=messages,
            tools=tools,
            timeout=self.llm_response_timeout,
            num_retries=0,
            **model_kwargs,
            **self.orchestrator_extra_args,
        )
        usage.record(response)
        return response

    async def _handle_calls(
        self,
        client: HarborTaskTools,
        calls: list[Any],
        advertised_names: set[str],
        messages: list[dict[str, Any]],
        attempted_tool_calls: list[int],
    ) -> None:
        deferred: list[dict[str, Any]] = []
        try:
            for call in calls:
                if attempted_tool_calls[0] >= self.max_tool_calls:
                    raise RuntimeError("MCP Atlas exhausted its tool call limit")
                attempted_tool_calls[0] += 1
                deferred.extend(
                    await self._execute_tool(client, call, advertised_names, messages)
                )
        finally:
            messages.extend(deferred)

    async def _execute_tool(
        self,
        client: HarborTaskTools,
        call: Any,
        advertised_names: set[str],
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not isinstance(call, dict):
            self._append_tool_error(call, messages, "Tool call must be an object")
            return []
        function = call.get("function")
        if not isinstance(function, dict):
            self._append_tool_error(
                call, messages, "Tool call function must be an object"
            )
            return []
        name = function.get("name")
        if not isinstance(name, str) or name not in advertised_names:
            self._append_tool_error(call, messages, f"Unsupported tool: {name!r}")
            return []
        raw_arguments = function.get("arguments")
        if not isinstance(raw_arguments, str):
            self._append_tool_error(
                call, messages, "Tool arguments must be a valid JSON object"
            )
            return []
        try:
            parsed = json.loads(raw_arguments)
        except json.JSONDecodeError:
            self._append_tool_error(
                call, messages, "Tool arguments must be a valid JSON object"
            )
            return []
        if not isinstance(parsed, dict):
            self._append_tool_error(
                call, messages, "Tool arguments must be a valid JSON object"
            )
            return []
        arguments = deepcopy(parsed)
        if name == "met-museum_get-museum-object":
            arguments["returnImage"] = False
        result = await client.call_tool(name, arguments)
        result_copy = deepcopy(result)
        content = result_copy.get("content")
        if self.tool_output_cap is not None and isinstance(content, list):
            result_copy["content"] = cap_tool_content(content, self.tool_output_cap)
        immediate, deferred = mcp_result_messages(
            result_copy,
            self._call_id(call),
            name,
            self.model_name,
        )
        messages.extend(immediate)
        return deferred

    @staticmethod
    def _assistant_message(response: Any) -> dict[str, Any]:
        choices = AtlasAgent._field(response, "choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("MCP Atlas model response requires choices")
        message = AtlasAgent._field(choices[0], "message")
        if isinstance(message, dict):
            result = deepcopy(message)
        elif hasattr(message, "model_dump"):
            result = message.model_dump(exclude_none=True)
        else:
            raise RuntimeError("MCP Atlas assistant message must be an object")
        if not isinstance(result, dict):
            raise RuntimeError("MCP Atlas assistant message must be an object")
        result["role"] = "assistant"
        return result

    @staticmethod
    def _field(value: Any, name: str) -> Any:
        if isinstance(value, dict):
            return value.get(name)
        return getattr(value, name, None)

    @staticmethod
    def _call_id(call: Any) -> str:
        if isinstance(call, dict) and isinstance(call.get("id"), str):
            return call["id"]
        return ""

    @staticmethod
    def _append_tool_error(
        call: Any, messages: list[dict[str, Any]], error: str
    ) -> None:
        function = call.get("function") if isinstance(call, dict) else None
        function = function if isinstance(function, dict) else {}
        name = function.get("name")
        messages.append(
            {
                "role": "tool",
                "tool_call_id": AtlasAgent._call_id(call),
                "name": name if isinstance(name, str) else "unknown",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"type": "tool_error", "error": error[:256]}
                        ),
                    }
                ],
            }
        )


__all__ = ["AtlasAgent"]
