"""Direct Harbor port of the APEX-SWE text-action policy.
See ``PORTS.md`` for source attribution and corrective runtime guards.
"""

from __future__ import annotations

import asyncio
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
from litellm.exceptions import AuthenticationError, ContextWindowExceededError
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_core.benchmark_agents.apex_swe_model import (
    context_limit,
    prepare_history,
    request_options,
)
from ge_core.benchmark_agents.apex_swe_policy import (
    APEX_SWE_SOURCE_REVISION,
    ApexTodo,
    episode_prompt,
    initial_prompt,
    is_complete,
    parse_actions,
)
from ge_core.benchmark_agents.apex_terminal import ApexTerminal
from ge_core.benchmark_agents.artifacts import write_port_artifacts
from ge_core.benchmark_agents.exec_env import task_exec_scope
from ge_core.benchmark_agents.model import (
    DIRECT_MODEL_CONNECTION,
    Usage,
    scoped_model_kwargs,
    with_run_sampling,
)
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = APEX_SWE_SOURCE_REVISION
MAX_NATIVE_RESPONSE_BYTES = 1_048_576
MAX_TRANSCRIPT_BYTES = 16_777_216


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _project_fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    if value is None:
        raise RuntimeError("APEX-SWE model response must be an object")
    result = {}
    for name in names:
        field = _field(value, name)
        if field is None:
            continue
        dump = getattr(field, "model_dump", None)
        if callable(dump):
            field = dump(exclude_none=True)
        if (
            len(json.dumps(field, ensure_ascii=False).encode("utf-8"))
            > MAX_NATIVE_RESPONSE_BYTES
        ):
            raise ValueError("APEX-SWE native response field exceeds artifact limit")
        result[name] = deepcopy(field)
    return result


class _Transcript(list[dict[str, Any]]):
    """A transcript with an incrementally maintained serialized byte quota."""

    def __init__(self, entries: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self._serialized_bytes = 2
        for entry in entries or []:
            self.append(entry)

    def append(self, entry: dict[str, Any]) -> None:
        entry_bytes = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        added_bytes = entry_bytes + (1 if self else 0)
        if self._serialized_bytes + added_bytes > MAX_TRANSCRIPT_BYTES:
            raise ValueError("APEX-SWE transcript exceeds artifact limit")
        super().append(entry)
        self._serialized_bytes += added_bytes

    def pop_tail(self) -> dict[str, Any]:
        entry = super().pop()
        entry_bytes = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        self._serialized_bytes -= entry_bytes + (1 if self else 0)
        return entry


def _response_content(response: Any) -> Any:
    choices = _field(response, "choices")
    if not isinstance(choices, list) or not choices:
        return None
    message = _field(choices[0], "message")
    return _field(message, "content")


def require_text(response: Any) -> str:
    """Return a source response only when it is nonblank text."""
    content = _response_content(response)
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("APEX-SWE requires a nonblank text response")
    return content


class ApexSWEAgent(BaseAgent):
    """Run APEX-SWE text actions through one Harbor-owned terminal."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, int | bool] = {
        "max_steps": 100,
        "timeout": 1800,
        "llm_response_timeout": 600,
        "tool_call_timeout": 120,
        "todo_tool_enabled": False,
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
            raise ValueError(f"Unsupported APEX-SWE option(s): {names}")
        if mcp_servers:
            raise ValueError("APEX-SWE does not accept MCP configuration")
        if load_trajectory is not None:
            raise ValueError("APEX-SWE does not support trajectory resume")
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
            raise ValueError("APEX-SWE requires model_name")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None")
        self.system_prompt = system_prompt
        config = self._validate_config(agent_config_values)
        # The run's sampling replaces the source's 0.1 and any configured value.
        self.orchestrator_extra_args = request_options(
            self.model_name,
            with_run_sampling(
                orchestrator_extra_args,
                temperature=sampling_temperature,
                top_p=sampling_top_p,
            ),
        )
        self.max_steps = int(config["max_steps"])
        self.timeout = config["timeout"]
        self.llm_response_timeout = config["llm_response_timeout"]
        self.tool_call_timeout = config["tool_call_timeout"]
        self.todo_tool_enabled = bool(config["todo_tool_enabled"])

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
            if name == "max_steps":
                if type(value) is not int or value < 1:
                    raise ValueError("max_steps must be a positive integer")
            elif name == "todo_tool_enabled":
                if type(value) is not bool:
                    raise ValueError("todo_tool_enabled must be a boolean")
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
        return "apex-swe-integration"

    def version(self) -> str:
        return UPSTREAM_REVISION

    async def setup(self, environment: BaseEnvironment) -> None:
        return None

    async def _complete(self, messages: list[dict[str, Any]], usage: Usage) -> Any:
        request = deepcopy(messages)
        model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
        for attempt in range(3):
            usage.begin_call()
            try:
                response = await litellm.acompletion(
                    model=self.model_name,
                    messages=deepcopy(request),
                    timeout=self.llm_response_timeout,
                    num_retries=0,
                    **model_kwargs,
                    **self.orchestrator_extra_args,
                )
            except asyncio.CancelledError:
                raise
            except (AuthenticationError, ContextWindowExceededError):
                raise
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(4)
                continue
            usage.record(response)
            return response
        raise AssertionError("unreachable")

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        transcript = _Transcript()
        usage = Usage()
        session = uuid4().hex
        status = "failed"
        primary: BaseException | None = None
        capture = None
        system = []
        if self.system_prompt is not None:
            message = {"role": "system", "content": self.system_prompt}
            system.append(message)
            transcript.append({**deepcopy(message), "phase": "policy"})
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": "harbor-environment-persistent-terminal",
        }

        try:
            capture = begin_direct_port_source(type(self), context)
            await self._run_policy(
                instruction,
                environment,
                system,
                transcript,
                usage,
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
                    messages=list(transcript),
                    name=self.name(),
                    model=self.model_name,
                    revision=UPSTREAM_REVISION,
                    session=session,
                    status=value,
                    usage=usage.as_dict(),
                    extra_env=self.extra_env,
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
        instruction: str,
        environment: BaseEnvironment,
        system: list[dict[str, Any]],
        transcript: _Transcript,
        usage: Usage,
    ) -> None:
        todos = ApexTodo() if self.todo_tool_enabled else None
        initial = initial_prompt(instruction, todo_enabled=self.todo_tool_enabled)
        if todos is not None:
            initial += f"\n\nINITIAL TODO LIST:\n{todos.render()}"
        prompt = initial
        history: list[dict[str, Any]] = []

        with task_exec_scope(environment, self.extra_env):
            async with asyncio.timeout(self.timeout):
                async with ApexTerminal(
                    environment, timeout_sec=self.tool_call_timeout
                ) as terminal:
                    capacity = context_limit(self.model_name)
                    max_tokens = self.orchestrator_extra_args.get("max_tokens")
                    if type(max_tokens) is int:
                        capacity -= max_tokens
                    if capacity < 1:
                        raise ValueError(
                            "max_tokens must be smaller than the model context limit"
                        )
                    for step in range(1, self.max_steps + 1):
                        user = {"role": "user", "content": prompt}
                        history = prepare_history(
                            self.model_name,
                            history,
                            capacity,
                            fixed=system + [user],
                        )
                        transcript.append({**deepcopy(user), "phase": "episode"})
                        response = await self._complete(
                            system + history + [user], usage
                        )
                        self._record_response(transcript, response)
                        text = require_text(response)
                        history.extend(
                            [
                                deepcopy(user),
                                {"role": "assistant", "content": text},
                            ]
                        )
                        action_results = []
                        for action in parse_actions(text):
                            action_results.append(
                                await self._execute_action(
                                    action, terminal, todos, transcript
                                )
                            )
                        for outcome in await terminal.poll_running_actions():
                            action_results.append(outcome["result"])
                            self._record_action_result(
                                outcome["action"], outcome["result"], transcript
                            )
                        if (
                            is_complete(text)
                            and step == self.max_steps
                            and terminal.has_running_actions
                        ):
                            for outcome in await terminal.wait_for_running_actions():
                                action_results.append(outcome["result"])
                                self._record_action_result(
                                    outcome["action"], outcome["result"], transcript
                                )
                        action_failed = any(
                            result.get("success") is False for result in action_results
                        )
                        if (
                            is_complete(text)
                            and not action_failed
                            and not terminal.has_running_actions
                        ):
                            return
                        prompt = episode_prompt(
                            step + 1,
                            initial,
                            await terminal.snapshot(),
                            todos.render() if todos is not None else None,
                            action_results,
                        )
        raise RuntimeError("APEX-SWE exhausted its step limit")

    @staticmethod
    def _record_response(transcript: _Transcript, response: Any) -> None:
        raw = ApexSWEAgent._bounded_native_response(response)
        content = _response_content(response)
        entry = {
            "role": "assistant",
            "content": content if isinstance(content, str) else "",
            "phase": "episode",
            "native_response": raw,
        }
        transcript.append(entry)

    @staticmethod
    def _bounded_native_response(response: Any) -> dict[str, Any]:
        choices = _field(response, "choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("APEX-SWE model response has no choices")
        choice = choices[0]
        message = _field(choice, "message")
        bounded_message = _project_fields(
            message, ("role", "content", "reasoning_content", "refusal")
        )
        bounded_choice = _project_fields(choice, ("index", "finish_reason"))
        bounded_choice["message"] = bounded_message
        bounded = _project_fields(
            response, ("id", "model", "object", "created", "system_fingerprint")
        )
        if (usage := _field(response, "usage")) is not None:
            bounded["usage"] = _project_fields(
                usage,
                (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "prompt_tokens_details",
                    "completion_tokens_details",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ),
            )
        bounded["choices"] = [bounded_choice]
        if (
            len(json.dumps(bounded, ensure_ascii=False).encode("utf-8"))
            > MAX_NATIVE_RESPONSE_BYTES
        ):
            raise ValueError("APEX-SWE native response exceeds artifact limit")
        return bounded

    @staticmethod
    async def _execute_action(
        action: dict[str, Any],
        terminal: ApexTerminal,
        todos: ApexTodo | None,
        transcript: _Transcript,
    ) -> dict[str, Any]:
        tool = action.get("tool")
        evidence = {
            "role": "system",
            "content": "Action execution did not return a result.",
            "phase": "action",
            "native_action": deepcopy(action),
        }
        transcript.append(evidence)
        if tool == "terminal":
            try:
                command = action.get("command")
                if not isinstance(command, str) or not command.strip():
                    raise ValueError("terminal command must be nonblank text")
                result = await terminal.execute(
                    command, duration=action.get("duration")
                )
            except (TypeError, ValueError) as error:
                result = {"success": False, "error": str(error)}
        elif tool == "todo" and todos is not None:
            operation = str(action.get("action"))
            params = {
                key: value
                for key, value in action.items()
                if key not in {"tool", "action"}
            }
            result = todos.execute(operation, **params)
        else:
            result = {"success": False, "error": f"Unknown tool: {tool}"}
        ApexSWEAgent._replace_action_result(evidence, result, transcript)
        return result

    @staticmethod
    def _record_action_result(
        action: dict[str, Any], result: dict[str, Any], transcript: _Transcript
    ) -> None:
        evidence = {
            "role": "system",
            "content": "Delayed action completion did not return a result.",
            "phase": "action",
            "native_action": deepcopy(action),
        }
        transcript.append(evidence)
        ApexSWEAgent._replace_action_result(evidence, result, transcript)

    @staticmethod
    def _replace_action_result(
        evidence: dict[str, Any], result: dict[str, Any], transcript: _Transcript
    ) -> None:
        completed_evidence = {
            **evidence,
            "content": json.dumps(result, ensure_ascii=False),
            "native_result": deepcopy(result),
        }
        placeholder = transcript.pop_tail()
        try:
            transcript.append(completed_evidence)
        except BaseException:
            transcript.append(placeholder)
            raise
