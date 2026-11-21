"""Direct Harbor port of Archipelago's Apache-2.0 Singleshot strategy.
See ``PORTS.md`` for attribution and intentional Harbor adaptations.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
from contextlib import suppress
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from litellm import get_model_info
from litellm.exceptions import Timeout as LiteLLMTimeout
from litellm.utils import trim_messages

from ge_core.benchmark_agents.answer_delivery import (
    deliver_answer,
    validate_answer_path,
)
from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.exec_env import task_exec_scope
from ge_core.benchmark_agents.model import (
    DIRECT_MODEL_CONNECTION,
    Usage,
    completion_options,
    scoped_model_kwargs,
)
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
STREAM_CLOSE_TIMEOUT = 5.0
MAX_STREAM_BYTES = 8 * 1024 * 1024
MAX_STREAM_CHUNKS = 10_000
_INPUT_RESERVE = 1000


class _TerminalResponseError(RuntimeError):
    def __init__(self, status: str, classification: str) -> None:
        super().__init__(
            f"Archipelago Singleshot terminated with {status}/{classification}"
        )
        self.status = status
        self.classification = classification


class _PartialStreamError(RuntimeError):
    def __init__(
        self,
        cause: BaseException,
        response: Any,
        reasoning: str,
        reported_usage: Any | None,
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.response = response
        self.reasoning = reasoning
        self.reported_usage = reported_usage


def normalize_content(content: Any) -> str:
    """Normalize source-compatible response content to text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and "text" in part:
                text_parts.append(str(part["text"]))
            elif isinstance(part, str):
                text_parts.append(part)
        return "\n".join(text_parts) if text_parts else str(content)
    return str(content)


def classify_empty_response(
    finish_reason: str | None,
    completion_tokens: int,
    max_tokens: int | None,
) -> tuple[str, str]:
    """Classify one empty model response without regeneration."""
    if finish_reason == "length":
        if max_tokens is None:
            return "failed", "default_cap_exhausted"
        return "failed", "unanswered_budget"
    if (finish_reason or "").lower() == "content_filter":
        return "failed", "content_filter"
    return "error", "no_final_answer"


def _tool_definitions(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise TypeError("tools must be a list of OpenAI function schemas")
    validated: list[dict[str, Any]] = []
    for tool in value:
        if not isinstance(tool, dict) or set(tool) != {"type", "function"}:
            raise ValueError("tools must contain OpenAI function schemas")
        function = tool.get("function")
        if tool.get("type") != "function" or not isinstance(function, dict):
            raise ValueError("tools must contain OpenAI function schemas")
        if set(function) - {"name", "description", "parameters", "strict"}:
            raise ValueError("tools must contain OpenAI function schemas")
        if not isinstance(function.get("name"), str) or not function["name"]:
            raise ValueError("tools must contain named OpenAI function schemas")
        if "description" in function and not isinstance(function["description"], str):
            raise ValueError("tool descriptions must be strings")
        if "parameters" in function and not isinstance(function["parameters"], dict):
            raise ValueError("tool parameters must be JSON schema dictionaries")
        if "strict" in function and type(function["strict"]) is not bool:
            raise ValueError("tool strict must be a boolean")
        validated.append(copy.deepcopy(tool))
    return validated


def _completion_tokens(usage: Any) -> int:
    value = (
        usage.get("completion_tokens")
        if isinstance(usage, dict)
        else getattr(usage, "completion_tokens", None)
    )
    return value if type(value) is int and value > 0 else 0


def _reasoning_delta(chunk: Any) -> str:
    choices = getattr(chunk, "choices", None)
    if not choices:
        return ""
    delta = getattr(choices[0], "delta", None)
    reasoning = getattr(delta, "reasoning_content", None)
    return reasoning if isinstance(reasoning, str) else ""


def _discard_task_result(task: asyncio.Task[Any]) -> None:
    with suppress(BaseException):
        task.exception()


async def _close_stream(stream: Any) -> None:
    close = getattr(stream, "aclose", None)
    if close is None:
        return
    task = asyncio.create_task(close())
    try:
        done, _ = await asyncio.wait({task}, timeout=STREAM_CLOSE_TIMEOUT)
        if task not in done:
            raise TimeoutError(
                "Archipelago Singleshot stream close exceeded "
                f"{STREAM_CLOSE_TIMEOUT:g} seconds"
            )
        await task
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(_discard_task_result)


def _chunk_size(chunk: Any) -> int:
    dump = getattr(chunk, "model_dump_json", None)
    value = dump(exclude_none=True) if dump is not None else repr(chunk)
    return len(value.encode("utf-8", errors="replace"))


async def _consume_stream(
    stream: Any,
    messages: list[dict[str, Any]],
    partial_evidence: list[tuple[Any, str, Any | None]] | None = None,
) -> tuple[Any, str, Any | None]:
    chunks: list[Any] = []
    reasoning_parts: list[str] = []
    refusal_parts: list[str] = []
    reported_usage: Any | None = None
    total_bytes = 0
    primary: BaseException | None = None
    try:
        async for chunk in stream:
            chunk_bytes = _chunk_size(chunk)
            if (
                len(chunks) >= MAX_STREAM_CHUNKS
                or total_bytes + chunk_bytes > MAX_STREAM_BYTES
            ):
                raise _TerminalResponseError("error", "stream_output_limit")
            chunks.append(chunk)
            total_bytes += chunk_bytes
            if getattr(chunk, "usage", None) is not None:
                reported_usage = chunk.usage
            if reasoning := _reasoning_delta(chunk):
                reasoning_parts.append(reasoning)
            choices = getattr(chunk, "choices", None)
            delta = getattr(choices[0], "delta", None) if choices else None
            refusal = getattr(delta, "refusal", None)
            if isinstance(refusal, str):
                refusal_parts.append(refusal)
    except BaseException as error:
        primary = error

    def build_response() -> Any | None:
        response: Any = litellm.stream_chunk_builder(chunks, messages=messages)
        if response is None:
            return None
        # LiteLLM 1.109 keeps the provider from usage-only chunks on the stream.
        provider = getattr(stream, "_upstream_provider", None)
        if isinstance(provider, str) and provider:
            response._hidden_params.setdefault("upstream_provider", provider)
        if refusal_parts:
            response_message: Any = response.choices[0].message
            response_message.refusal = "".join(refusal_parts)
        return response

    def retain_partial_evidence() -> None:
        if partial_evidence is None or not chunks:
            return
        response = build_response()
        if response is not None:
            partial_evidence.append(
                (response, "".join(reasoning_parts), reported_usage)
            )

    if isinstance(primary, asyncio.CancelledError):
        retain_partial_evidence()

    try:
        await _close_stream(stream)
    except BaseException as close_error:
        if primary is not None:
            primary.add_note(f"Stream cleanup also failed: {close_error!r}")
            raise primary from close_error
        if isinstance(close_error, (asyncio.CancelledError, TimeoutError)):
            retain_partial_evidence()
        raise
    if primary is not None:
        if isinstance(primary, _TerminalResponseError) or not chunks:
            raise primary
        if isinstance(primary, asyncio.CancelledError):
            raise primary
        response = build_response()
        if response is None:
            raise primary
        raise _PartialStreamError(
            primary,
            response,
            "".join(reasoning_parts),
            reported_usage,
        ) from primary
    if not chunks:
        raise _TerminalResponseError("error", "empty_stream")
    response = build_response()
    if response is None:
        raise _TerminalResponseError("error", "empty_stream")
    return response, "".join(reasoning_parts), reported_usage


class ArchipelagoSingleshotAgent(BaseAgent):
    """Make one streamed request and record its terminal output."""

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
            raise ValueError(f"Unsupported Archipelago Singleshot option(s): {names}")
        if load_trajectory is not None:
            raise ValueError(
                "Archipelago Singleshot does not support trajectory resume"
            )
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
            raise ValueError("Archipelago Singleshot requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        self.final_answer_path = validate_answer_path(final_answer_path)
        self.agent_config_values = self._validate_config(agent_config_values)
        self.llm_response_timeout = self.agent_config_values["llm_response_timeout"]
        self.options, self.max_input_tokens, self.tools = self._validate_extra_args(
            orchestrator_extra_args
        )
        self.max_tokens = self.options.get("max_tokens")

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
    def _validate_extra_args(
        values: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], int | None, list[dict[str, Any]]]:
        if values is not None and not isinstance(values, dict):
            raise TypeError("orchestrator_extra_args must be a dictionary or None")
        configured = dict(values or {})
        raw_input = configured.pop("max_input_tokens", None)
        if raw_input is not None and (type(raw_input) is not int or raw_input <= 1000):
            raise ValueError("max_input_tokens must be an integer greater than 1000")
        raw_tools = configured.pop("tools", [])
        return completion_options(configured), raw_input, _tool_definitions(raw_tools)

    @staticmethod
    def name() -> str:
        return "archipelago-singleshot"

    def version(self) -> str:
        return UPSTREAM_REVISION

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

    def _trim_limit(self) -> int | None:
        if self.max_input_tokens is not None:
            return self.max_input_tokens - _INPUT_RESERVE
        try:
            model_info = get_model_info(self.model_name)
        except Exception:
            return None
        max_input = model_info.get("max_input_tokens")
        if type(max_input) is not int:
            return None
        configured_output = self.max_tokens
        model_output = model_info.get("max_output_tokens")
        output_budget = (
            configured_output
            if type(configured_output) is int
            else model_output
            if type(model_output) is int
            else 0
        )
        limit = max_input - output_budget - _INPUT_RESERVE
        if limit <= 0:
            raise ValueError("Known model input budget is nonpositive after reserves")
        return limit

    def _trimmed_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        copied = copy.deepcopy(messages)
        limit = self._trim_limit()
        if limit is None:
            return copied
        return list(trim_messages(copied, self.model_name, max_tokens=limit))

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
        partial_evidence: list[tuple[Any, str, Any | None]] = []
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": "terminal-model-output-only",
        }

        try:
            capture = begin_direct_port_source(type(self), context)
            if self.mcp_servers:
                raise ValueError("Archipelago Singleshot does not support task MCP")
            trimmed_messages = self._trimmed_messages(messages)
            messages = copy.deepcopy(trimmed_messages)
            model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
            usage.begin_call()
            async with asyncio.timeout(self.llm_response_timeout):
                stream = await litellm.acompletion(
                    model=self.model_name,
                    messages=trimmed_messages,
                    tools=self.tools,
                    stream=True,
                    stream_options={"include_usage": True},
                    num_retries=0,
                    timeout=self.llm_response_timeout,
                    **self.options,
                    **model_kwargs,
                )
                response, streamed_reasoning, reported_usage = await _consume_stream(
                    stream, trimmed_messages, partial_evidence
                )
            usage.record(
                SimpleNamespace(
                    usage=reported_usage,
                    provider=getattr(response, "provider", None),
                    _hidden_params=getattr(response, "_hidden_params", None),
                )
            )
            answer = self._accept_response(
                response, streamed_reasoning, reported_usage, messages, context
            )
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
            self._record_partial_evidence(partial_evidence, messages, usage)
            finish_direct_port_source(capture, context, primary_error=error)
            self._finish_failure(error, messages, "cancelled", usage, session, context)
            raise
        except _PartialStreamError as error:
            self._append_response(
                error.response,
                error.reasoning,
                error.reported_usage,
                messages,
            )
            usage.record(
                SimpleNamespace(
                    usage=error.reported_usage,
                    provider=getattr(error.response, "provider", None),
                    _hidden_params=getattr(error.response, "_hidden_params", None),
                )
            )
            status = (
                "error"
                if isinstance(error.cause, (TimeoutError, LiteLLMTimeout))
                else "failed"
            )
            finish_direct_port_source(capture, context, primary_error=error.cause)
            self._finish_failure(error.cause, messages, status, usage, session, context)
            raise error.cause from error
        except _TerminalResponseError as error:
            self._record_empty_evidence(messages, context, error.classification)
            finish_direct_port_source(capture, context, primary_error=error)
            self._finish_failure(error, messages, error.status, usage, session, context)
            raise
        except (TimeoutError, LiteLLMTimeout) as error:
            self._record_partial_evidence(partial_evidence, messages, usage)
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
        streamed_reasoning: str,
        reported_usage: Any | None,
        messages: list[dict[str, Any]],
        context: AgentContext,
    ) -> str:
        message, choice = self._append_response(
            response, streamed_reasoning, reported_usage, messages
        )
        if message.get("tool_calls"):
            classification = "unexecuted_tool_call"
            self._mark_empty_evidence(message, context, classification)
            raise _TerminalResponseError("failed", classification)
        if isinstance(message.get("refusal"), str) and message["refusal"].strip():
            classification = "model_refusal"
            self._mark_empty_evidence(message, context, classification)
            raise _TerminalResponseError("failed", classification)
        if message["content"].strip():
            return message["content"]
        status, classification = classify_empty_response(
            getattr(choice, "finish_reason", None),
            _completion_tokens(reported_usage),
            self.max_tokens,
        )
        self._mark_empty_evidence(message, context, classification)
        raise _TerminalResponseError(status, classification)

    def _record_partial_evidence(
        self,
        partial_evidence: list[tuple[Any, str, Any | None]],
        messages: list[dict[str, Any]],
        usage: Usage,
    ) -> None:
        if not partial_evidence:
            return
        response, reasoning, reported_usage = partial_evidence[-1]
        self._append_response(response, reasoning, reported_usage, messages)
        usage.record(
            SimpleNamespace(
                usage=reported_usage,
                provider=getattr(response, "provider", None),
                _hidden_params=getattr(response, "_hidden_params", None),
            )
        )

    @staticmethod
    def _append_response(
        response: Any,
        streamed_reasoning: str,
        reported_usage: Any | None,
        messages: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], Any]:
        choices = getattr(response, "choices", None)
        if not choices:
            raise _TerminalResponseError("error", "no_choices")
        choice = choices[0]
        message = choice.message.model_dump(exclude_none=True)
        message["role"] = "assistant"
        message["content"] = normalize_content(message.get("content"))
        if streamed_reasoning and not message.get("reasoning_content"):
            message["reasoning_content"] = streamed_reasoning
        message["response_metadata"] = response.model_dump(
            exclude={"choices"}, exclude_none=True
        )
        if reported_usage is None:
            message["response_metadata"].pop("usage", None)
        elif hasattr(reported_usage, "model_dump"):
            message["response_metadata"]["usage"] = reported_usage.model_dump(
                exclude_none=True
            )
        else:
            message["response_metadata"]["usage"] = copy.deepcopy(reported_usage)
        message["response_metadata"]["finish_reason"] = getattr(
            choice, "finish_reason", None
        )
        messages.append(message)
        return message, choice

    @staticmethod
    def _mark_empty_evidence(
        message: dict[str, Any], context: AgentContext, classification: str
    ) -> None:
        message["empty_answer_class"] = classification
        context.metadata = {
            **(context.metadata or {}),
            "empty_answer_class": classification,
        }

    def _record_empty_evidence(
        self,
        messages: list[dict[str, Any]],
        context: AgentContext,
        classification: str,
    ) -> None:
        if messages and messages[-1].get("role") == "assistant":
            self._mark_empty_evidence(messages[-1], context, classification)
            return
        message = {"role": "assistant", "content": ""}
        self._mark_empty_evidence(message, context, classification)
        messages.append(message)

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
