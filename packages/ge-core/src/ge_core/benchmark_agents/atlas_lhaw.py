"""Direct Harbor port of Scale MCP Atlas LHAW's Python policy.
See ``PORTS.md`` for pinned-source attribution and Harbor corrections.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_cli_core.models.model_shapes import names_self_hosted_model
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

UPSTREAM_REVISION = "5e39dbe398fefccd1590e4f8b2c71a47bca11ec1"


def _is_self_hosted_model(model: str) -> bool:
    provider, separator, model_id = model.partition("/")
    return names_self_hosted_model(model) or (
        separator == "/" and provider == "openai" and names_self_hosted_model(model_id)
    )


def _is_anthropic(model: str) -> bool:
    if _is_self_hosted_model(model):
        return False
    lowered = model.lower()
    return "anthropic/" in lowered or "claude" in lowered


def _is_gemini(model: str) -> bool:
    return not _is_self_hosted_model(model) and "gemini" in model.lower()


def _strip_additional_properties(schema: Any) -> None:
    if not isinstance(schema, dict):
        return
    schema.pop("additionalProperties", None)
    for key in (
        "additionalItems",
        "contains",
        "contentSchema",
        "else",
        "if",
        "items",
        "not",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    ):
        child = schema.get(key)
        if isinstance(child, dict):
            _strip_additional_properties(child)
        elif isinstance(child, list):
            for item in child:
                _strip_additional_properties(item)
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        children = schema.get(key)
        if isinstance(children, list):
            for child in children:
                _strip_additional_properties(child)
    for key in (
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependencies",
        "dependentSchemas",
    ):
        children = schema.get(key)
        if isinstance(children, dict):
            for child in children.values():
                _strip_additional_properties(child)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant: {value}")


def _has_only_finite_numbers(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_has_only_finite_numbers(item) for item in value)
    if isinstance(value, dict):
        return all(_has_only_finite_numbers(item) for item in value.values())
    return True


def lhaw_request(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]], model: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Copy and apply LHAW's provider-specific request transformations."""
    request_messages = deepcopy(messages)
    request_tools = deepcopy(tools)
    for tool in request_tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            raise ValueError("Malformed Atlas LHAW tool definition")
        function["strict"] = False

    if _is_gemini(model):
        for tool in request_tools:
            parameters = tool["function"].get("parameters")
            _strip_additional_properties(parameters)

    if _is_anthropic(model):
        cacheable: list[tuple[int, int | None]] = []
        for index, message in enumerate(request_messages):
            content = message.get("content")
            if isinstance(content, str) and content:
                cacheable.append((index, None))
                continue
            if not isinstance(content, list):
                continue
            for part_index in range(len(content) - 1, -1, -1):
                part = content[part_index]
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                    and part["text"]
                ):
                    cacheable.append((index, part_index))
                    break
        limit = 3 if request_tools else 4
        for message_index, cache_part_index in cacheable[-limit:]:
            content = request_messages[message_index]["content"]
            if cache_part_index is None:
                request_messages[message_index]["content"] = [
                    {
                        "type": "text",
                        "text": content,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
            else:
                content[cache_part_index]["cache_control"] = {"type": "ephemeral"}
        if request_tools:
            request_tools[-1]["function"]["cache_control"] = {"type": "ephemeral"}
    return request_messages, request_tools


class AtlasLHAWAgent(BaseAgent):
    """Run the Atlas LHAW Python loop through Harbor task MCP."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, Any] = {
        "max_turns": 20,
        "timeout": 10800,
        "llm_response_timeout": 300,
        "tool_call_timeout": 60,
        "max_tool_calls": 100,
        "max_tool_output_bytes": 32 * 1024 * 1024,
        "enabled_tools": None,
    }
    INTEGER_CONFIGS = {"max_turns", "max_tool_calls", "max_tool_output_bytes"}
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
        if kwargs:
            names = ", ".join(sorted(kwargs))
            raise ValueError(f"Unsupported Atlas LHAW option(s): {names}")
        if load_trajectory is not None:
            raise ValueError("Atlas LHAW does not support trajectory resume")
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
            raise ValueError("Atlas LHAW requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        config = self._validate_config(agent_config_values)
        self.orchestrator_extra_args = completion_options(orchestrator_extra_args)
        self.max_turns = cast(int, config["max_turns"])
        self.timeout = cast(float, config["timeout"])
        self.llm_response_timeout = cast(float, config["llm_response_timeout"])
        self.tool_call_timeout = cast(float, config["tool_call_timeout"])
        self.max_tool_calls = cast(int, config["max_tool_calls"])
        self.max_tool_output_bytes = cast(int, config["max_tool_output_bytes"])
        self.enabled_tools = cast(list[str] | None, config["enabled_tools"])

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
        if "enabled_tools" in configured:
            enabled = configured["enabled_tools"]
            valid = (
                enabled is None
                or isinstance(enabled, list)
                and bool(enabled)
                and all(isinstance(name, str) and name.strip() for name in enabled)
                and len(set(enabled)) == len(enabled)
            )
            if not valid:
                raise ValueError(
                    "enabled_tools must be None or a nonempty list of unique "
                    "nonblank strings"
                )
            result["enabled_tools"] = list(enabled) if enabled is not None else None
        return result

    @staticmethod
    def name() -> str:
        return "mcp-atlas-lhaw-python"

    def version(self) -> str:
        return UPSTREAM_REVISION

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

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
        decision_count = [0]
        attempted_tool_calls = [0]
        retained_tool_output_bytes = [0]
        session = uuid4().hex
        selected_catalog: list[dict[str, Any]] | None = None
        selected_names: list[str] = []
        status = "failed"
        primary: BaseException | None = None
        capture = None
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": "harbor-task-mcp-stdio",
            "selected_tool_names": selected_names,
            "decision_count": 0,
        }
        try:
            capture = begin_direct_port_source(type(self), context)
            if not self.mcp_servers:
                raise ValueError("Atlas LHAW requires MCP definitions")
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
                                "Atlas LHAW received an empty MCP catalog"
                            )
                        selected_catalog = self._select_catalog(catalog)
                        selected_names = [
                            tool["function"]["name"] for tool in selected_catalog
                        ]
                        context.metadata["selected_tool_names"] = list(selected_names)
                        await self._run_policy(
                            client,
                            selected_catalog,
                            messages,
                            usage,
                            decision_count,
                            attempted_tool_calls,
                            retained_tool_output_bytes,
                        )
            status = "completed"
        except asyncio.CancelledError as error:
            status = "cancelled"
            primary = error
            raise
        except (TimeoutError, LiteLLMTimeout) as error:
            status = "error"
            primary = error
            raise
        except BaseException as error:
            primary = error
            raise
        finally:
            usage.populate_context(context)
            context.metadata["selected_tool_names"] = list(selected_names)
            context.metadata["decision_count"] = decision_count[0]

            def persist_status(value: str) -> None:
                write_port_artifacts(
                    self.logs_dir,
                    messages=messages,
                    name=self.name(),
                    model=self.model_name,
                    revision=UPSTREAM_REVISION,
                    session=session,
                    status=value,
                    usage=usage.as_dict(),
                    extra_env=self.extra_env,
                    tool_definitions=selected_catalog,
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

    def _select_catalog(self, catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
        available: dict[str, dict[str, Any]] = {}
        for tool in catalog:
            function = tool.get("function") if isinstance(tool, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(name, str) or not name:
                raise RuntimeError("Atlas LHAW received a malformed MCP catalog")
            available[name] = tool
        if self.enabled_tools is None:
            return deepcopy(catalog)
        unknown = [name for name in self.enabled_tools if name not in available]
        if unknown:
            raise ValueError("Unknown enabled tool name(s): " + ", ".join(unknown))
        requested = set(self.enabled_tools)
        return deepcopy(
            [tool for tool in catalog if tool["function"]["name"] in requested]
        )

    async def _run_policy(
        self,
        client: HarborTaskTools,
        catalog: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        usage: Usage,
        decision_count: list[int],
        attempted_tool_calls: list[int],
        retained_tool_output_bytes: list[int],
    ) -> None:
        names = {tool["function"]["name"] for tool in catalog}
        for _ in range(self.max_turns):
            request_messages, request_tools = lhaw_request(
                messages, catalog, self.model_name
            )
            model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
            decision_count[0] += 1
            usage.begin_call()
            response = await litellm.acompletion(
                model=self.model_name,
                messages=request_messages,
                tools=request_tools,
                num_retries=0,
                timeout=self.llm_response_timeout,
                **self.orchestrator_extra_args,
                **model_kwargs,
            )
            usage.record(response)
            assistant = self._assistant_message(response)
            messages.append(assistant)
            calls = assistant.get("tool_calls")
            if calls is None or calls == []:
                content = assistant.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise RuntimeError("Atlas LHAW requires a nonblank final response")
                return
            if not isinstance(calls, list):
                raise RuntimeError("Atlas LHAW tool_calls must be a list")
            await self._handle_calls(
                client,
                calls,
                names,
                messages,
                attempted_tool_calls,
                retained_tool_output_bytes,
            )
        raise RuntimeError("Atlas LHAW exhausted its turn limit")

    async def _handle_calls(
        self,
        client: HarborTaskTools,
        calls: list[Any],
        names: set[str],
        messages: list[dict[str, Any]],
        attempted_tool_calls: list[int],
        retained_tool_output_bytes: list[int],
    ) -> None:
        deferred: list[dict[str, Any]] = []
        try:
            for call in calls:
                if attempted_tool_calls[0] >= self.max_tool_calls:
                    raise RuntimeError("Atlas LHAW exhausted its tool call limit")
                attempted_tool_calls[0] += 1
                deferred.extend(
                    await self._execute_tool(
                        client,
                        call,
                        names,
                        messages,
                        retained_tool_output_bytes,
                    )
                )
        finally:
            messages.extend(deferred)

    async def _execute_tool(
        self,
        client: HarborTaskTools,
        call: Any,
        names: set[str],
        messages: list[dict[str, Any]],
        retained_tool_output_bytes: list[int],
    ) -> list[dict[str, Any]]:
        if not isinstance(call, dict):
            raise RuntimeError("Atlas LHAW tool call must be an object")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise RuntimeError("Atlas LHAW tool call requires an ID")
        function = call.get("function")
        if not isinstance(function, dict):
            raise RuntimeError("Atlas LHAW tool call function must be an object")
        name = function.get("name")
        if not isinstance(name, str) or name not in names:
            raise RuntimeError(f"Atlas LHAW requested an unknown tool: {name!r}")
        raw_arguments = function.get("arguments")
        if not isinstance(raw_arguments, str):
            raise RuntimeError("Atlas LHAW tool arguments must be a valid JSON object")
        try:
            arguments = json.loads(
                raw_arguments,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, ValueError):
            raise RuntimeError(
                "Atlas LHAW tool arguments must be a valid JSON object"
            ) from None
        if not isinstance(arguments, dict) or not _has_only_finite_numbers(arguments):
            raise RuntimeError("Atlas LHAW tool arguments must be a valid JSON object")
        result = await client.call_tool(name, arguments)
        image_model = (
            "anthropic/" if _is_anthropic(self.model_name) else self.model_name
        )
        immediate, deferred = mcp_result_messages(result, call_id, name, image_model)
        message_bytes = len(
            json.dumps(
                [immediate, deferred],
                ensure_ascii=False,
                separators=(",", ":"),
                default=repr,
            ).encode("utf-8")
        )
        if retained_tool_output_bytes[0] + message_bytes > self.max_tool_output_bytes:
            raise RuntimeError("Atlas LHAW exhausted its tool output byte limit")
        retained_tool_output_bytes[0] += message_bytes
        messages.extend(immediate)
        return deferred

    @staticmethod
    def _assistant_message(response: Any) -> dict[str, Any]:
        choices = AtlasLHAWAgent._field(response, "choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("Atlas LHAW model response requires choices")
        message = AtlasLHAWAgent._field(choices[0], "message")
        result: Any
        if isinstance(message, dict):
            result = deepcopy(message)
        else:
            dump = getattr(message, "model_dump", None)
            result = dump() if callable(dump) else None
        if not isinstance(result, dict):
            raise RuntimeError("Atlas LHAW assistant message must be an object")
        result["role"] = "assistant"
        return result

    @staticmethod
    def _field(value: Any, name: str) -> Any:
        if isinstance(value, dict):
            return value.get(name)
        return getattr(value, name, None)


__all__ = ["AtlasLHAWAgent", "lhaw_request"]
