"""Direct Harbor port of EnterpriseBench's two-phase ReAct policy.
See ``PORTS.md`` for source attribution and corrective lifecycle guards.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import litellm
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_core.benchmark_agents.apex_swe_model import context_limit, count_history
from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.enterprisebench_policy import (
    ACTION_STOP_SEQUENCES,
    ENTERPRISEBENCH_SOURCE_REVISION,
    EnterpriseToolSchemas,
    base_prompt,
    parse_action,
    parse_thinking,
    phase_prompt,
    request_history,
)
from ge_core.benchmark_agents.exec_env import task_exec_scope
from ge_core.benchmark_agents.model import (
    DIRECT_MODEL_CONNECTION,
    Usage,
    completion_options,
    scoped_model_kwargs,
    with_run_sampling,
)
from ge_core.benchmark_agents.task_tools import HarborTaskTools, TaskToolError
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = ENTERPRISEBENCH_SOURCE_REVISION
MAX_OBSERVATION_CHARS = 65_536
MAX_NATIVE_RESULT_BYTES = 65_536
MAX_NATIVE_RESPONSE_BYTES = 1_048_576
MAX_TRANSCRIPT_BYTES = 16_777_216
_RESERVED_ACTIONS = {"Final Answer", "clarify"}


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
    raise RuntimeError("EnterpriseBench model response must be an object")


def _response_text(response: Any) -> str:
    choices = _field(response, "choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("EnterpriseBench model response has no choices")
    content = _field(_field(choices[0], "message"), "content")
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("EnterpriseBench requires a nonblank text response")
    return content


def _bounded_json(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    if len(text) <= MAX_OBSERVATION_CHARS:
        return text
    suffix = "\n[... characters omitted.]"
    return text[: MAX_OBSERVATION_CHARS - len(suffix)] + suffix


def _serialized_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _bounded_native_result(value: dict[str, Any]) -> dict[str, Any]:
    size = _serialized_bytes(value)
    if size <= MAX_NATIVE_RESULT_BYTES:
        return deepcopy(value)
    return {"truncated": True, "result_bytes": size}


def _status_code(error: Exception) -> int | None:
    direct = getattr(error, "status_code", None)
    if type(direct) is int:
        return direct
    response = getattr(error, "response", None)
    nested = getattr(response, "status_code", None)
    return nested if type(nested) is int else None


def _retryable_model_error(error: Exception) -> bool:
    status = _status_code(error)
    return isinstance(error, (TimeoutError, LiteLLMTimeout, ConnectionError)) or (
        status is not None and (status in {408, 409, 425, 429} or status >= 500)
    )


class _Transcript(list[dict[str, Any]]):
    """Transcript with an incrementally maintained serialized byte quota."""

    def __init__(self) -> None:
        super().__init__()
        self._serialized_bytes = 2

    def append(self, entry: dict[str, Any]) -> None:
        entry_bytes = _serialized_bytes(entry)
        added_bytes = entry_bytes + (1 if self else 0)
        if self._serialized_bytes + added_bytes > MAX_TRANSCRIPT_BYTES:
            raise ValueError("EnterpriseBench transcript exceeds artifact limit")
        super().append(entry)
        self._serialized_bytes += added_bytes


class EnterpriseBenchAgent(BaseAgent):
    """Run EnterpriseBench think/action cycles through Harbor task MCP."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, int | bool] = {
        "max_steps": 10,
        "max_cycles": 50,
        "timeout": 10800,
        "llm_response_timeout": 600,
        "tool_call_timeout": 60,
        "enable_clarification": False,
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
        sampling_temperature: float | None = None,
        sampling_top_p: float | None = None,
        extra_env: dict[str, str] | None = None,
        load_trajectory: str | Path | None = None,
        environment_logs_dir: PurePosixPath | None = None,
        **kwargs: Any,
    ) -> None:
        if kwargs:
            names = ", ".join(sorted(kwargs))
            raise ValueError(f"Unsupported EnterpriseBench option(s): {names}")
        if load_trajectory is not None:
            raise ValueError("EnterpriseBench does not support trajectory resume")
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
            raise ValueError("EnterpriseBench requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        config = self._validate_config(agent_config_values)
        if orchestrator_extra_args is not None and not isinstance(
            orchestrator_extra_args, dict
        ):
            raise TypeError("orchestrator_extra_args must be a dictionary or None")
        requested_options = dict(orchestrator_extra_args or {})
        if "stop" in requested_options:
            raise ValueError("EnterpriseBench action stop sequences are policy-owned")
        # The run's sampling replaces the source's 0.1 and any configured value.
        self.orchestrator_extra_args = completion_options(
            with_run_sampling(
                {"temperature": 0.1, "max_tokens": 8192, **requested_options},
                temperature=sampling_temperature,
                top_p=sampling_top_p,
            )
        )
        self.max_steps = int(config["max_steps"])
        self.max_cycles = int(config["max_cycles"])
        self.timeout = config["timeout"]
        self.llm_response_timeout = config["llm_response_timeout"]
        self.tool_call_timeout = config["tool_call_timeout"]
        self.enable_clarification = bool(config["enable_clarification"])

    @classmethod
    def _validate_config(
        cls, values: dict[str, Any] | None
    ) -> dict[str, int | float | bool]:
        if values is not None and not isinstance(values, dict):
            raise TypeError("agent_config_values must be a dictionary or None")
        configured = dict(values or {})
        unsupported = sorted(set(configured) - set(cls.CONFIG_DEFAULTS))
        if unsupported:
            raise ValueError(
                "Unsupported agent_config_values: " + ", ".join(unsupported)
            )
        result: dict[str, int | float | bool] = dict(cls.CONFIG_DEFAULTS)
        for name, value in configured.items():
            if name in {"max_steps", "max_cycles"}:
                if type(value) is not int or value < 1:
                    raise ValueError(f"{name} must be a positive integer")
            elif name == "enable_clarification":
                if type(value) is not bool:
                    raise ValueError("enable_clarification must be a boolean")
                if value:
                    raise ValueError("EnterpriseBench clarification is unsupported")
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
        return "enterprisebench-react"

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
        transcript = _Transcript()
        usage = Usage()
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
        }
        try:
            capture = begin_direct_port_source(type(self), context)
            self._validate_servers()
            with task_exec_scope(environment, self.extra_env):
                async with asyncio.timeout(self.timeout):
                    async with HarborTaskTools(
                        environment,
                        self.mcp_servers,
                        timeout_sec=self.tool_call_timeout,
                    ) as client:
                        catalog = await client.list_tools()
                        schemas = self._prepare_catalog(catalog)
                        history = self._initial_history(instruction, schemas.tools)
                        for message in history:
                            self._record(transcript, message, phase="initial")
                        answer = await self._run_policy(
                            instruction,
                            history,
                            schemas,
                            client,
                            usage,
                            transcript,
                        )
                        self._record(
                            transcript,
                            {"role": "assistant", "content": answer},
                            phase="final",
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
                    tool_definitions=catalog,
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

    def _validate_servers(self) -> None:
        if not self.mcp_servers:
            raise ValueError("EnterpriseBench requires MCP definitions")
        for server in self.mcp_servers:
            if server.transport != "stdio":
                raise ValueError("EnterpriseBench supports stdio MCP servers only")

    @staticmethod
    def _prepare_catalog(catalog: Any) -> EnterpriseToolSchemas:
        if not isinstance(catalog, list) or not catalog:
            raise RuntimeError("EnterpriseBench received an empty MCP catalog")
        schemas = EnterpriseToolSchemas(catalog)
        names = {tool["function"]["name"] for tool in schemas.tools}
        if names.intersection(_RESERVED_ACTIONS):
            raise ValueError("EnterpriseBench MCP catalog uses a reserved action name")
        return schemas

    def _initial_history(
        self, instruction: str, tools: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        source_prompt = base_prompt(tools)
        if self.system_prompt is not None:
            source_prompt = f"{self.system_prompt}\n\n{source_prompt}"
        return [
            {"role": "system", "content": source_prompt},
            {"role": "user", "content": instruction},
        ]

    @staticmethod
    def _record(
        transcript: list[dict[str, Any]],
        message: dict[str, Any],
        *,
        phase: str,
        **evidence: Any,
    ) -> None:
        saved = deepcopy(message)
        saved["phase"] = phase
        saved.update(deepcopy(evidence))
        transcript.append(saved)

    async def _phase(
        self,
        phase: str,
        instruction: str,
        history: list[dict[str, Any]],
        steps: list[dict[str, Any]],
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> str:
        prompt = phase_prompt(phase, instruction, steps)
        messages = self._request_messages(history, prompt)
        options = deepcopy(self.orchestrator_extra_args)
        if phase == "action":
            options["stop"] = list(ACTION_STOP_SEQUENCES)
        model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
        request_without_messages = {
            "model": self.model_name,
            "timeout": self.llm_response_timeout,
            "num_retries": 0,
            **deepcopy(model_kwargs),
            **deepcopy(options),
        }
        message_bytes = json.dumps(messages, ensure_ascii=False).encode("utf-8")
        native_request = {
            **request_without_messages,
            "effective_message_count": len(messages),
            "effective_messages_sha256": hashlib.sha256(message_bytes).hexdigest(),
        }
        usage.begin_call()
        for attempt in range(5):
            self._record(
                transcript,
                messages[-1],
                phase=phase,
                native_request=native_request,
                attempt=attempt + 1,
            )
            try:
                response = await litellm.acompletion(
                    model=self.model_name,
                    messages=deepcopy(messages),
                    timeout=self.llm_response_timeout,
                    num_retries=0,
                    **model_kwargs,
                    **options,
                )
                usage.record(response)
                raw = _dictionary(response)
                if _serialized_bytes(raw) > MAX_NATIVE_RESPONSE_BYTES:
                    raise ValueError(
                        "EnterpriseBench native response exceeds artifact limit"
                    )
                choices = _field(raw, "choices")
                first = choices[0] if isinstance(choices, list) and choices else None
                received = _field(_field(first, "message"), "content")
                self._record(
                    transcript,
                    {
                        "role": "assistant",
                        "content": received if isinstance(received, str) else "",
                    },
                    phase=phase,
                    native_response=raw,
                )
                text = _response_text(response)
            except Exception as error:
                if attempt == 4 or not _retryable_model_error(error):
                    raise
                await asyncio.sleep(15 * (attempt + 1))
                continue
            return text
        raise AssertionError("unreachable")

    def _request_messages(
        self, history: list[dict[str, Any]], prompt: str
    ) -> list[dict[str, Any]]:
        replay = request_history(history)
        phase_message = {"role": "user", "content": prompt}
        limit = int(context_limit(self.model_name) * 0.9)
        if count_history(self.model_name, replay + [phase_message]) <= limit:
            return replay + [phase_message]
        fixed = replay[:2] + [phase_message]
        if count_history(self.model_name, fixed) > limit:
            raise RuntimeError(
                "EnterpriseBench fixed request content exceeds context limit"
            )
        retained: list[dict[str, Any]] = []
        for message in reversed(replay[2:]):
            candidate = replay[:2] + [message, *retained, phase_message]
            if count_history(self.model_name, candidate) > limit:
                break
            retained.insert(0, message)
        return replay[:2] + retained + [phase_message]

    async def _run_policy(
        self,
        instruction: str,
        history: list[dict[str, Any]],
        schemas: EnterpriseToolSchemas,
        client: HarborTaskTools,
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> str:
        steps: list[dict[str, Any]] = []
        observations = 0
        for _ in range(self.max_cycles):
            thought = await self._phase(
                "think", instruction, history, steps, usage, transcript
            )
            thought_content = parse_thinking(thought)[1]
            history.append({"role": "assistant", "content": thought_content})
            steps.append({"type": "thought", "content": thought_content})

            action_text = await self._phase(
                "action", instruction, history, steps, usage, transcript
            )
            parsed = parse_action(action_text)
            name = parsed.get("action") or parsed.get("name", "")
            arguments = (
                parsed["action_input"]
                if "action_input" in parsed
                else parsed.get("arguments", {})
            )
            if name == "Final Answer":
                answer = arguments
                if not isinstance(answer, str) or not answer.strip():
                    raise RuntimeError(
                        "EnterpriseBench Final Answer requires a nonblank string"
                    )
                return answer
            if name == "clarify":
                raise RuntimeError("EnterpriseBench clarification is unsupported")

            if not isinstance(name, str) or name not in {
                tool["function"]["name"] for tool in schemas.tools
            }:
                self._failed_action(
                    parsed,
                    history,
                    steps,
                    transcript,
                    content=f"Unknown EnterpriseBench action: {name!r}",
                )
                continue

            if observations >= self.max_steps:
                raise RuntimeError("EnterpriseBench exhausted its step limit")
            try:
                validated = schemas.validate(name, arguments)
            except ValueError:
                self._failed_action(
                    parsed,
                    history,
                    steps,
                    transcript,
                    content="invalid EnterpriseBench tool arguments",
                )
                continue

            action_content = (
                f"Action: Using {name} with args: "
                f"{json.dumps(validated, ensure_ascii=False)}"
            )
            history.append({"role": "assistant", "content": action_content})
            steps.append(
                {
                    "type": "action",
                    "content": f"Using {name}: {validated}",
                    "tool_used": name,
                    "tool_input": deepcopy(validated),
                }
            )
            self._record(
                transcript,
                {"role": "assistant", "content": action_content},
                phase="execute",
                native_action=parsed,
                validated_arguments=validated,
            )
            try:
                result = await client.call_tool(name, validated)
            except TaskToolError as tool_error:
                result = {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": f"Tool execution failed: {tool_error}"}
                    ],
                }
            observation_text = _bounded_json(result)
            observation_content = (
                f"Observation: Tool '{name}' returned: {observation_text}"
            )
            history.append({"role": "user", "content": observation_content})
            steps.append(
                {
                    "type": "observation",
                    "content": f"Tool {name} returned: {observation_text}",
                    "tool_used": name,
                    "tool_output": observation_text,
                }
            )
            self._record(
                transcript,
                {"role": "user", "content": observation_content},
                phase="observe",
                native_result=_bounded_native_result(result),
            )
            observations += 1
        raise RuntimeError("EnterpriseBench exhausted its cycle limit")

    def _failed_action(
        self,
        parsed: dict[str, Any],
        history: list[dict[str, Any]],
        steps: list[dict[str, Any]],
        transcript: list[dict[str, Any]],
        *,
        content: str | None = None,
    ) -> None:
        attempted = json.dumps(parsed, ensure_ascii=False)
        action_message = {
            "role": "assistant",
            "content": f"Rejected action: {attempted}",
        }
        observation = content or "Invalid EnterpriseBench action"
        observation_message = {"role": "user", "content": f"Observation: {observation}"}
        history.extend([action_message, observation_message])
        steps.extend(
            [
                {"type": "action", "content": action_message["content"]},
                {"type": "observation", "content": observation},
            ]
        )
        self._record(
            transcript,
            action_message,
            phase="execute",
            native_action=parsed,
            action_status="failed",
        )
        self._record(transcript, observation_message, phase="observe")
