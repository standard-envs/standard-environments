"""Direct Harbor port of EnterpriseOps Gym's ReAct orchestrator.
See ``PORTS.md`` for source attribution and intentional timing differences.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.enterpriseops_tools import clean_schema
from ge_core.benchmark_agents.exec_env import task_exec_scope
from ge_core.benchmark_agents.model import (
    DIRECT_MODEL_CONNECTION,
    Usage,
    completion_options,
    scoped_model_kwargs,
)
from ge_core.benchmark_agents.task_tools import HarborTaskTools, TaskToolError
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = "271f2c357f763376997dfd16807fcde2474ae41b"
MAX_TOOL_RESULT_BYTES = 64 * 1024
MAX_RETAINED_TOOL_RESULT_BYTES = 256 * 1024


@dataclass
class EnterpriseExecutionAudit:
    """Track executor decisions and successful task transports for one history."""

    decision_count: int = 0
    tool_results: list[dict[str, Any]] = field(default_factory=list)


def _reject_nonfinite_json_number(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def response_text(response: dict[str, Any]) -> str:
    """Join supported text values from a normalized assistant response."""
    content = response.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    def text(part: Any) -> str:
        if isinstance(part, str):
            return part
        if isinstance(part, dict) and part.get("type") == "text":
            value = part.get("text")
            return value if isinstance(value, str) else ""
        return ""

    return "".join(map(text, content))


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _dictionary(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return deepcopy(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        result = dump(exclude_none=True)
        if isinstance(result, dict):
            return result
    raise RuntimeError("Model response message must be an object")


class EnterpriseOpsReActAgent(BaseAgent):
    """Run EnterpriseOps ReAct directly through Harbor-owned task MCP."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, int] = {
        "max_iterations": 50,
        "timeout": 10800,
        "llm_response_timeout": 600,
        "tool_call_timeout": 60,
    }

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
            raise ValueError(f"Unsupported EnterpriseOps ReAct option(s): {names}")
        if load_trajectory is not None:
            raise ValueError("EnterpriseOps ReAct does not support trajectory resume")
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
            raise ValueError("EnterpriseOps ReAct requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        config = self._validate_config(agent_config_values)
        self.orchestrator_extra_args = completion_options(orchestrator_extra_args)
        self.max_iterations = int(config["max_iterations"])
        self.timeout = config["timeout"]
        self.llm_response_timeout = config["llm_response_timeout"]
        self.tool_call_timeout = config["tool_call_timeout"]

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
            if name == "max_iterations" and (type(value) is not int or value < 1):
                raise ValueError("max_iterations must be a positive integer")
            if name != "max_iterations" and (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive finite number")
            result[name] = value
        return result

    @staticmethod
    def name() -> str:
        return "enterpriseops-react"

    def version(self) -> str:
        return UPSTREAM_REVISION

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

    async def _initial_messages(
        self,
        instruction: str,
        tools: list[dict[str, Any]],
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        messages = [
            {"role": "system", "content": self.system_prompt or ""},
            {"role": "user", "content": instruction},
        ]
        for message in messages:
            self._record_message(transcript, message, phase="execution")
        return messages

    @staticmethod
    def _record_message(
        transcript: list[dict[str, Any]],
        message: dict[str, Any],
        *,
        phase: str,
    ) -> None:
        """Save an independent phase-labeled transcript message."""
        saved = deepcopy(message)
        saved["phase"] = phase
        transcript.append(saved)

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        usage: Usage,
    ) -> dict[str, Any]:
        request_messages = deepcopy(messages)
        request_tools = self._model_tools(tools) if tools else []
        model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
        usage.begin_call()
        for attempt in range(3):
            try:
                request: dict[str, Any] = {
                    "model": self.model_name,
                    "messages": deepcopy(request_messages),
                    "timeout": self.llm_response_timeout,
                    "num_retries": 0,
                    **model_kwargs,
                    **self.orchestrator_extra_args,
                }
                if request_tools:
                    request["tools"] = deepcopy(request_tools)
                response = await litellm.acompletion(
                    **request,
                )
            except Exception:
                if attempt == 2:
                    raise
                continue
            usage.record(response)
            choices = _field(response, "choices")
            if not isinstance(choices, list) or not choices:
                raise RuntimeError("EnterpriseOps ReAct model response has no choices")
            message = _dictionary(_field(choices[0], "message"))
            message["role"] = "assistant"
            additional = message.get("additional_kwargs")
            if isinstance(additional, dict):
                for name in ("reasoning_details", "reasoning_content"):
                    if name in additional and name not in message:
                        message[name] = deepcopy(additional[name])
            return message
        raise AssertionError("unreachable")

    @staticmethod
    def _model_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(tools, list):
            raise ValueError("tools must be a list")
        cleaned = deepcopy(tools)
        for tool in cleaned:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict):
                raise ValueError("Malformed EnterpriseOps tool definition")
            parameters = function.get("parameters")
            if not isinstance(parameters, dict):
                raise ValueError("Malformed EnterpriseOps tool definition")
            function["parameters"] = clean_schema(parameters)
        return cleaned

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        transcript: list[dict[str, Any]] = []
        usage = Usage()
        session = uuid4().hex
        catalog: list[dict[str, Any]] | None = None
        model_catalog: list[dict[str, Any]] | None = None
        status = "failed"
        primary: BaseException | None = None
        capture = None
        context.metadata = context.metadata or {}
        context.metadata.update(
            port_identity=f"{self.name()}-direct-harbor",
            upstream_revision=UPSTREAM_REVISION,
            tool_adaptation="harbor-task-mcp-stdio",
        )
        try:
            capture = begin_direct_port_source(type(self), context)
            if not self.mcp_servers:
                raise ValueError("EnterpriseOps ReAct requires MCP definitions")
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
                                "EnterpriseOps ReAct received an empty MCP catalog"
                            )
                        model_catalog = self._model_tools(catalog)
                        messages = await self._initial_messages(
                            instruction, catalog, usage, transcript
                        )
                        await self._run_policy(
                            client, messages, catalog, usage, transcript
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

            def persist_status(value: str) -> None:
                write_port_artifacts(
                    self.logs_dir,
                    messages=transcript,
                    name=self.name(),
                    model=self.model_name,
                    revision=UPSTREAM_REVISION,
                    session=session,
                    status=value,
                    usage=usage.as_dict(),
                    extra_env=self.extra_env,
                    tool_definitions=model_catalog,
                )

            if primary is not None:
                finish_direct_port_source(capture, context, primary_error=primary)
                try:
                    persist_status(status)
                except Exception as artifact_error:
                    primary.add_note(
                        f"Artifact persistence also failed: {artifact_error!r}"
                    )
                    raise primary from artifact_error
            else:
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
                persist_status(status)

    async def _run_policy(
        self,
        client: HarborTaskTools,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> None:
        await self._execute_history(
            messages,
            tools,
            client,
            usage,
            transcript,
            phase="execution",
        )

    async def _execute_history(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        client: HarborTaskTools,
        usage: Usage,
        transcript: list[dict[str, Any]],
        *,
        phase: str,
        audit: EnterpriseExecutionAudit | None = None,
    ) -> str:
        """Execute one EnterpriseOps history and return its terminal text."""
        names = {tool["function"]["name"] for tool in tools}
        tool_call_count = 0
        retained_tool_result_bytes = 0
        for _ in range(self.max_iterations):
            if audit is not None:
                audit.decision_count += 1
            response = await self._complete(messages, tools, usage)
            messages.append(response)
            self._record_message(transcript, response, phase=phase)
            calls = response.get("tool_calls")
            if not calls:
                summary = response_text(response)
                if not summary.strip():
                    raise RuntimeError(
                        "EnterpriseOps ReAct requires a nonblank final response"
                    )
                return summary
            if not isinstance(calls, list):
                raise RuntimeError("EnterpriseOps ReAct tool_calls must be a list")
            self._validate_tool_call_batch(calls)
            if len(calls) > self.max_iterations - tool_call_count:
                raise RuntimeError("EnterpriseOps ReAct exceeded its tool-call limit")
            tool_call_count += len(calls)
            for call in calls:
                observation, retained_bytes = await self._tool_observation(
                    client,
                    call,
                    names,
                    max_result_bytes=min(
                        MAX_TOOL_RESULT_BYTES,
                        MAX_RETAINED_TOOL_RESULT_BYTES - retained_tool_result_bytes,
                    ),
                    audit=audit,
                )
                retained_tool_result_bytes += retained_bytes
                messages.append(observation)
                self._record_message(transcript, observation, phase=phase)
        raise RuntimeError("EnterpriseOps ReAct exhausted its iteration limit")

    @staticmethod
    def _validate_tool_call_batch(calls: list[Any]) -> None:
        call_ids: set[str] = set()
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                raise RuntimeError("EnterpriseOps ReAct tool call must be an object")
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise RuntimeError("EnterpriseOps ReAct tool call requires an ID")
            if call_id in call_ids:
                raise RuntimeError("EnterpriseOps ReAct tool call IDs must be unique")
            call_ids.add(call_id)

    async def _tool_observation(
        self,
        client: HarborTaskTools,
        call: Any,
        names: set[str],
        *,
        max_result_bytes: int,
        audit: EnterpriseExecutionAudit | None = None,
    ) -> tuple[dict[str, Any], int]:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise RuntimeError("EnterpriseOps ReAct tool call must be an object")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id:
            raise RuntimeError("EnterpriseOps ReAct tool call requires an ID")
        function = call["function"]
        name = function.get("name")
        if not isinstance(name, str) or name not in names:
            return self._bounded_observation(call_id, f"Unsupported tool: {name!r}"), 0
        arguments = function.get("arguments")
        try:
            parsed = (
                json.loads(
                    arguments,
                    parse_constant=_reject_nonfinite_json_number,
                )
                if isinstance(arguments, str)
                else arguments
            )
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if not isinstance(parsed, dict) or self._contains_nonfinite_number(parsed):
            return (
                self._bounded_observation(
                    call_id, "Tool arguments must be a valid JSON object"
                ),
                0,
            )
        if max_result_bytes <= 0:
            return (
                self._bounded_observation(
                    call_id, "Tool result byte budget is exhausted"
                ),
                0,
            )
        try:
            result = await client.call_tool(name, parsed)
        except TaskToolError as tool_error:
            return (
                self._bounded_observation(
                    call_id, f"Tool execution failed: {tool_error}"
                ),
                0,
            )
        try:
            serialized_result = json.dumps(result, allow_nan=False)
        except (TypeError, ValueError):
            error_message = "Tool result must be valid JSON"
            bounded_result: dict[str, Any] = {
                "type": "tool_error",
                "error": error_message,
            }
            if audit is not None:
                audit.tool_results.append(
                    deepcopy(
                        {"name": name, "arguments": parsed, "result": bounded_result}
                    )
                )
            return self._bounded_observation(call_id, error_message), 0
        result_bytes = len(serialized_result.encode("utf-8"))
        if result_bytes > max_result_bytes:
            error_message = f"Tool result exceeded the {max_result_bytes}-byte limit"
            bounded_result = {
                "type": "tool_error",
                "error": error_message,
                "result_bytes": result_bytes,
            }
            if audit is not None:
                audit.tool_results.append(
                    deepcopy(
                        {"name": name, "arguments": parsed, "result": bounded_result}
                    )
                )
            return self._bounded_observation(call_id, error_message), 0
        if audit is not None:
            audit.tool_results.append(
                deepcopy({"name": name, "arguments": parsed, "result": result})
            )
        return (
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": serialized_result,
            },
            result_bytes,
        )

    @classmethod
    def _contains_nonfinite_number(cls, value: Any) -> bool:
        if isinstance(value, float):
            return not math.isfinite(value)
        if isinstance(value, dict):
            return any(cls._contains_nonfinite_number(item) for item in value.values())
        if isinstance(value, list):
            return any(cls._contains_nonfinite_number(item) for item in value)
        return False

    @staticmethod
    def _bounded_observation(call_id: str, error: str) -> dict[str, Any]:
        return {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps({"type": "tool_error", "error": error[:256]}),
        }
