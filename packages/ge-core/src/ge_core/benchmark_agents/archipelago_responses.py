"""Direct Harbor port of Archipelago's Apache-2.0 Responses strategy."""

from __future__ import annotations

import asyncio
import copy
import logging
import math
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_core.benchmark_agents.answer_delivery import (
    deliver_answer,
    validate_answer_path,
)
from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.exec_env import task_exec_scope
from ge_core.benchmark_agents.model import (
    DIRECT_MODEL_CONNECTION,
    Usage,
    scoped_model_kwargs,
)
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
_RESPONSE_OPTION_FIELDS = {
    "max_output_tokens",
    "temperature",
    "top_p",
    "reasoning",
    "tools",
}
_PROVIDER_TOOL_BOUNDARIES = {
    "file_search_call": "provider-hosted-action",
    "code_interpreter_call": "provider-hosted-action",
    "image_generation_call": "provider-hosted-action",
    "mcp_call": "provider-hosted-action",
    "mcp_list_tools": "provider-hosted-action",
    "tool_search_call": "provider-hosted-action",
    "computer_call": "client-action-request",
    "local_shell_call": "client-action-request",
    "shell_call": "client-action-request",
    "apply_patch_call": "client-action-request",
    "custom_tool_call": "client-action-request",
    "mcp_approval_request": "client-action-request",
    "program": "client-action-request",
    "function_call_output": "recorded-action-output",
    "computer_call_output": "recorded-action-output",
    "program_output": "recorded-action-output",
    "tool_search_output": "recorded-action-output",
    "local_shell_call_output": "recorded-action-output",
    "shell_call_output": "recorded-action-output",
    "apply_patch_call_output": "recorded-action-output",
    "mcp_approval_response": "recorded-action-output",
    "custom_tool_call_output": "recorded-action-output",
    "additional_tools": "tool-catalog-event",
}


class _TerminalResponseError(RuntimeError):
    pass


def _response_dict(response: Any) -> dict[str, Any]:
    if hasattr(response, "model_dump"):
        value = response.model_dump()
    elif isinstance(response, dict):
        value = copy.deepcopy(response)
    else:
        value = dict(response)
    return value if isinstance(value, dict) else dict(value)


def parse_responses_output(response: Any) -> dict[str, Any]:
    """Parse Responses output while retaining every native output item."""
    response_value = _response_dict(response)
    output = response_value.get("output") or []
    raw_output_items = copy.deepcopy(output) if isinstance(output, list) else []
    text_parts: list[str] = []
    function_calls: list[dict[str, Any]] = []
    web_search_calls: list[dict[str, Any]] = []
    provider_tool_events: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []
    reasoning_parts: list[str] = []

    for item in raw_output_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "message":
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text":
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        text_parts.append(text)
                    raw_annotations = part.get("annotations") or []
                    if isinstance(raw_annotations, list):
                        annotations.extend(
                            copy.deepcopy(annotation)
                            for annotation in raw_annotations
                            if isinstance(annotation, dict)
                        )
                elif part.get("type") == "refusal":
                    refusal = part.get("refusal")
                    if isinstance(refusal, str) and refusal:
                        text_parts.append(f"[REFUSAL]: {refusal}")
        elif item_type == "function_call":
            function_calls.append(
                {
                    "id": copy.deepcopy(item.get("id")),
                    "call_id": copy.deepcopy(item.get("call_id")),
                    "name": copy.deepcopy(item.get("name")),
                    "arguments": copy.deepcopy(item.get("arguments")),
                    "type": "function_call",
                }
            )
        elif item_type == "tool_call":
            function = item.get("function")
            function = function if isinstance(function, dict) else {}
            function_calls.append(
                {
                    "id": copy.deepcopy(item.get("id")),
                    "call_id": copy.deepcopy(item.get("id")),
                    "name": copy.deepcopy(function.get("name")),
                    "arguments": copy.deepcopy(function.get("arguments")),
                    "type": "function_call",
                }
            )
        elif item_type == "web_search_call":
            action = item.get("action")
            action = action if isinstance(action, dict) else {}
            web_search_calls.append(
                {
                    "id": copy.deepcopy(item.get("id")),
                    "query": copy.deepcopy(action.get("query")),
                    "status": copy.deepcopy(item.get("status")),
                    "type": "web_search_call",
                }
            )
        elif item_type == "reasoning":
            for field, part_type in (
                ("content", "reasoning_text"),
                ("summary", "summary_text"),
            ):
                parts = item.get(field) or []
                if not isinstance(parts, list):
                    continue
                for part in parts:
                    if not isinstance(part, dict) or part.get("type") != part_type:
                        continue
                    reasoning = part.get("text")
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_parts.append(reasoning)
        elif isinstance(item_type, str) and item_type in _PROVIDER_TOOL_BOUNDARIES:
            provider_tool_events.append(
                {
                    "type": item_type,
                    "boundary": _PROVIDER_TOOL_BOUNDARIES[item_type],
                    "native_item": copy.deepcopy(item),
                }
            )

    return {
        "text": "".join(text_parts),
        "function_calls": function_calls,
        "web_search_calls": web_search_calls,
        "provider_tool_events": provider_tool_events,
        "annotations": annotations,
        "reasoning_content": "\n".join(reasoning_parts) or None,
        "raw_output_items": raw_output_items,
    }


def _validate_tools(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise TypeError("tools must be a list of Responses-native tool dictionaries")
    tools: list[dict[str, Any]] = []
    for tool in value:
        if not isinstance(tool, dict):
            raise TypeError("tools must contain Responses-native tool dictionaries")
        tool_type = tool.get("type")
        if not isinstance(tool_type, str) or not tool_type:
            raise ValueError("Responses-native tools require a nonempty string type")
        if tool_type == "function":
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("Responses function tools require a nonempty name")
            if "description" in tool and not isinstance(tool["description"], str):
                raise ValueError("Responses function tool descriptions must be strings")
            if not isinstance(tool.get("parameters"), dict):
                raise ValueError(
                    "Responses function tool parameters must be dictionaries"
                )
            if "strict" in tool and type(tool["strict"]) is not bool:
                raise ValueError("Responses function tool strict must be a boolean")
        tools.append(copy.deepcopy(tool))
    return tools


def _validate_reasoning(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise TypeError("reasoning must be a dictionary")
    unsupported = set(value) - {"effort", "summary"}
    if unsupported:
        names = ", ".join(sorted(map(str, unsupported)))
        raise ValueError(f"Unsupported reasoning field(s): {names}")
    if any(not isinstance(item, str) for item in value.values()):
        raise ValueError("reasoning effort and summary must be strings")
    return copy.deepcopy(value)


def _validate_options(
    values: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if values is not None and not isinstance(values, dict):
        raise TypeError("orchestrator_extra_args must be a dictionary or None")
    configured = dict(values or {})
    unsupported = set(configured) - _RESPONSE_OPTION_FIELDS
    if unsupported:
        names = ", ".join(sorted(map(str, unsupported)))
        raise ValueError(f"Unsupported Responses option(s): {names}")

    raw_tools = configured.pop("tools", [])
    tools = _validate_tools(raw_tools)
    if "max_output_tokens" in configured:
        value = configured["max_output_tokens"]
        if type(value) is not int or value < 1:
            raise ValueError("max_output_tokens must be a positive integer")
    for name in ("temperature", "top_p"):
        if name not in configured:
            continue
        value = configured[name]
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Invalid {name}")
        lower_valid = value >= 0
        upper = 2 if name == "temperature" else 1
        if not lower_valid or value > upper:
            raise ValueError(f"Invalid {name}")
    if "reasoning" in configured:
        configured["reasoning"] = _validate_reasoning(configured["reasoning"])
    return configured, tools


def _chat_tool_calls(function_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for call in function_calls:
        call_id = call.get("call_id")
        recorded_id = (
            call_id if isinstance(call_id, str) and call_id else call.get("id")
        )
        if not isinstance(recorded_id, str) or not recorded_id:
            continue
        calls.append(
            {
                "id": recorded_id,
                "type": "function",
                "function": {
                    "name": copy.deepcopy(call.get("name")),
                    "arguments": copy.deepcopy(call.get("arguments")),
                },
            }
        )
    return calls


class ArchipelagoResponsesAgent(BaseAgent):
    """Make one native Responses request and record its terminal output."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, int] = {"llm_response_timeout": 600}

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        logger: logging.Logger | None = None,
        mcp_servers: list[MCPServerConfig] | None = None,
        skills_dir: str | None = None,
        *,
        system_prompt: str | None = None,
        final_answer_path: str | None = None,
        agent_config_values: dict[str, Any] | None = None,
        orchestrator_extra_args: dict[str, Any] | None = None,
        extra_env: dict[str, str] | None = None,
        load_trajectory: str | Path | None = None,
        environment_logs_dir: PurePosixPath | None = None,
        **kwargs: Any,
    ) -> None:
        if kwargs:
            names = ", ".join(sorted(kwargs))
            raise ValueError(f"Unsupported Archipelago Responses option(s): {names}")
        if load_trajectory is not None:
            raise ValueError("Archipelago Responses does not support trajectory resume")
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
            raise ValueError("Archipelago Responses requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        self.final_answer_path = validate_answer_path(final_answer_path)
        self.agent_config_values = self._validate_config(agent_config_values)
        self.llm_response_timeout = self.agent_config_values["llm_response_timeout"]
        self.options, self.tools = _validate_options(orchestrator_extra_args)

    @classmethod
    def _validate_config(cls, values: dict[str, Any] | None) -> dict[str, int | float]:
        if values is not None and not isinstance(values, dict):
            raise TypeError("agent_config_values must be a dictionary or None")
        configured = dict(values or {})
        unsupported = set(configured) - set(cls.CONFIG_DEFAULTS)
        if unsupported:
            names = ", ".join(sorted(map(str, unsupported)))
            raise ValueError(f"Unsupported agent_config_values: {names}")
        result: dict[str, int | float] = dict(cls.CONFIG_DEFAULTS)
        value = configured.get("llm_response_timeout")
        if value is not None:
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(
                    "llm_response_timeout must be a positive finite number"
                )
            result["llm_response_timeout"] = value
        return result

    @staticmethod
    def name() -> str:
        return "archipelago-responses"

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
        session = uuid4().hex
        capture = None
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": "native-provider-events-not-task-execution",
        }

        try:
            capture = begin_direct_port_source(type(self), context)
            if self.mcp_servers:
                raise ValueError("Archipelago Responses does not support task MCP")
            model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
            usage.begin_call()
            async with asyncio.timeout(self.llm_response_timeout):
                response = await litellm.aresponses(
                    model=self.model_name,
                    input=copy.deepcopy(messages),
                    tools=self.tools,
                    store=False,
                    truncation="disabled",
                    timeout=self.llm_response_timeout,
                    num_retries=0,
                    **self.options,
                    **model_kwargs,
                )
            usage.record_responses(response)
            answer = self._accept_response(response, messages, context)
            if self.final_answer_path is not None:
                with task_exec_scope(
                    environment,
                    self.extra_env,
                    connection_spec=self.MODEL_CONNECTION,
                ):
                    await deliver_answer(
                        environment,
                        answer,
                        self.final_answer_path,
                        logs_dir=self.logs_dir,
                    )
        except asyncio.CancelledError as error:
            finish_direct_port_source(capture, context, primary_error=error)
            self._finish_failure(error, messages, "cancelled", usage, session, context)
            raise
        except (TimeoutError, LiteLLMTimeout) as error:
            finish_direct_port_source(capture, context, primary_error=error)
            self._finish_failure(error, messages, "error", usage, session, context)
            raise
        except Exception as error:
            finish_direct_port_source(capture, context, primary_error=error)
            self._finish_failure(error, messages, "failed", usage, session, context)
            raise

        try:
            usage.populate_context(context)
            self._write_artifacts(messages, "completed", usage.as_dict(), session)
        except Exception as error:
            finish_direct_port_source(capture, context, primary_error=error)
            raise
        try:
            finish_direct_port_source(capture, context)
        except DirectPortSourceError as error:
            self._finish_failure(error, messages, "failed", usage, session, context)
            raise

    def _accept_response(
        self,
        response: Any,
        messages: list[dict[str, Any]],
        context: AgentContext,
    ) -> str:
        response_value = _response_dict(response)
        parsed = parse_responses_output(response_value)
        parsed_for_transcript = copy.deepcopy(parsed)
        parsed_for_transcript.pop("raw_output_items", None)
        message: dict[str, Any] = {
            "role": "assistant",
            "content": parsed["text"],
            "responses_parsed": parsed_for_transcript,
            "responses_raw": response_value,
        }
        if parsed["reasoning_content"] is not None:
            message["reasoning_content"] = parsed["reasoning_content"]
        tool_calls = _chat_tool_calls(parsed["function_calls"])
        if tool_calls:
            message["tool_calls"] = tool_calls
        messages.append(message)

        provider_status = response_value.get("status")
        if provider_status is not None and provider_status != "completed":
            context.metadata = {
                **(context.metadata or {}),
                "responses_status": provider_status,
            }
            raise _TerminalResponseError(
                f"Archipelago Responses provider status was {provider_status}"
            )
        if parsed["function_calls"]:
            context.metadata = {
                **(context.metadata or {}),
                "responses_status": "unexecuted_tool_call",
            }
            raise _TerminalResponseError("Archipelago Responses unexecuted_tool_call")
        if any(
            event.get("boundary") == "client-action-request"
            for event in parsed["provider_tool_events"]
        ):
            context.metadata = {
                **(context.metadata or {}),
                "responses_status": "unexecuted_client_action",
            }
            raise _TerminalResponseError(
                "Archipelago Responses unexecuted_client_action"
            )
        provider_event = bool(
            parsed["web_search_calls"] or parsed["provider_tool_events"]
        )
        if (
            not parsed["text"].strip()
            and not parsed["function_calls"]
            and not provider_event
        ):
            context.metadata = {
                **(context.metadata or {}),
                "responses_status": "empty_output",
            }
            raise _TerminalResponseError("Archipelago Responses empty_output")
        return parsed["text"]

    def _write_artifacts(
        self,
        messages: list[dict[str, Any]],
        status: str,
        usage: dict[str, Any],
        session: str,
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
            tool_definitions=self.tools or None,
        )

    def _finish_failure(
        self,
        error: BaseException,
        messages: list[dict[str, Any]],
        status: str,
        usage: Usage,
        session: str,
        context: AgentContext,
    ) -> None:
        usage.populate_context(context)
        try:
            self._write_artifacts(messages, status, usage.as_dict(), session)
        except Exception as artifact_error:
            error.add_note(f"Artifact persistence also failed: {artifact_error!r}")
            raise error from artifact_error
