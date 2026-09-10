"""Direct Harbor port of Archipelago's Apache-2.0 ReAct Toolbelt policy.
See ``PORTS.md`` for pinned-source attribution and Harbor adaptations.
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
from litellm.exceptions import ContextWindowExceededError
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
from ge_core.benchmark_agents.toolbelt_context import ReSumContext, limit_tool_result
from ge_core.benchmark_agents.toolbelt_state import (
    META_TOOL_NAMES,
    ToolbeltState,
    parse_final_answer,
)
from ge_core.harbor.source_identity import (
    DirectPortSourceError,
    begin_direct_port_source,
    finish_direct_port_source,
)

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
_SUMMARY_SYSTEM = "Summarize AI agent work sessions."
_CONTINUE = "Continue. Use final_answer when done."
_NO_TOOLS = (
    "No tools called. Use final_answer to submit your answer. "
    "Please continue completing the task."
)


class _TerminalStatusError(RuntimeError):
    def __init__(self, status: str):
        super().__init__(f"Toolbelt final_answer status={status}")
        self.status = status


class ArchipelagoReActToolbeltAgent(BaseAgent):
    """Run Archipelago's ReAct Toolbelt directly through Harbor task MCP."""

    MODEL_CONNECTION = DIRECT_MODEL_CONNECTION
    SUPPORTS_ATIF = True
    CONFIG_DEFAULTS: dict[str, int] = {
        "max_steps": 250,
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
        unsupported = sorted(kwargs)
        if unsupported:
            raise ValueError(
                "Unsupported Archipelago ReAct Toolbelt option(s): "
                + ", ".join(unsupported)
            )
        if load_trajectory is not None:
            raise ValueError(
                "Archipelago ReAct Toolbelt does not support trajectory resume"
            )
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
            raise ValueError("Archipelago ReAct Toolbelt requires model_name")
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
        return "archipelago-react-toolbelt"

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
        active: list[dict[str, Any]] = []
        if self.system_prompt is not None:
            active.append({"role": "system", "content": self.system_prompt})
        active.append({"role": "user", "content": instruction})
        raw = deepcopy(active)
        usage = Usage()
        session = uuid4().hex
        catalog: list[dict[str, Any]] | None = None
        status = "failed"
        primary: BaseException | None = None
        compactions = [0]
        capture = None
        context.metadata = {
            **(context.metadata or {}),
            "port_identity": f"{self.name()}-direct-harbor",
            "upstream_revision": UPSTREAM_REVISION,
            "tool_adaptation": "harbor-task-mcp-stdio",
        }

        try:
            capture = begin_direct_port_source(type(self), context)
            if not self.mcp_servers:
                raise ValueError("Archipelago ReAct Toolbelt requires MCP definitions")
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
                                "Archipelago ReAct Toolbelt received an empty MCP "
                                "catalog"
                            )
                        state = ToolbeltState(catalog)
                        await self._run_policy(
                            client, state, active, raw, usage, compactions
                        )
            status = "completed"
        except _TerminalStatusError as error:
            status = error.status
            primary = error
            raise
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
            context.metadata["compaction_count"] = compactions[0]
            usage_values = {**usage.as_dict(), "compaction_count": compactions[0]}

            def persist_status(value: str) -> None:
                write_port_artifacts(
                    self.logs_dir,
                    messages=raw,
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
        state: ToolbeltState,
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
        usage: Usage,
        compactions: list[int],
    ) -> None:
        resum = ReSumContext(self.model_name)
        for _ in range(self.max_steps):
            if resum.should_summarize(active):
                before = len(active)
                try:
                    active[:] = await resum.summarize(
                        active,
                        lambda prompt: self._summarize(prompt, raw, usage),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                else:
                    if len(active) < before:
                        compactions[0] += 1

            model_kwargs = self._model_kwargs()
            try:
                usage.begin_call()
                response = await litellm.acompletion(
                    model=self.model_name,
                    messages=active,
                    tools=state.advertised_tools(),
                    timeout=self.llm_response_timeout,
                    num_retries=0,
                    **model_kwargs,
                    **self.orchestrator_extra_args,
                )
            except ContextWindowExceededError:
                before = len(active)
                active[:] = await resum.summarize(
                    active,
                    lambda prompt: self._summarize(prompt, raw, usage),
                )
                if len(active) >= before:
                    raise
                compactions[0] += 1
                continue
            except LiteLLMTimeout:
                continue

            usage.record(response)
            choices = self._field(response, "choices")
            if not choices:
                self._append_both(active, raw, {"role": "user", "content": _CONTINUE})
                continue
            response_message = self._message_dict(self._field(choices[0], "message"))
            self._append_both(active, raw, response_message)
            tool_calls = response_message.get("tool_calls")
            if tool_calls is None or tool_calls == []:
                self._append_both(active, raw, {"role": "user", "content": _NO_TOOLS})
                continue
            self._validate_call_envelope(tool_calls)
            if await self._handle_calls(
                client, state, cast(list[dict[str, Any]], tool_calls), active, raw
            ):
                return
        raise RuntimeError("Archipelago ReAct Toolbelt exhausted its step limit")

    async def _summarize(
        self, prompt: str, raw: list[dict[str, Any]], usage: Usage
    ) -> object:
        request = [
            {"role": "system", "content": _SUMMARY_SYSTEM},
            {"role": "user", "content": prompt},
        ]
        raw.extend(
            {**deepcopy(message), "summary_audit": "request"} for message in request
        )
        try:
            model_kwargs = self._model_kwargs()
            usage.begin_call()
            response = await litellm.acompletion(
                model=self.model_name,
                messages=request,
                tools=[],
                timeout=self.llm_response_timeout,
                num_retries=0,
                **model_kwargs,
                **self.orchestrator_extra_args,
            )
            usage.record(response)
            choices = self._field(response, "choices")
            if not choices:
                raise ValueError("Summarization returned empty response")
            message = self._message_dict(self._field(choices[0], "message"))
            content = self._text_content(message.get("content"))
            raw.append(
                {
                    "role": "assistant",
                    "content": content,
                    "summary_audit": "response",
                }
            )
            if not content.strip():
                raise ValueError("Summarization returned empty content")
            return content
        except BaseException:
            raw.append(
                {
                    "role": "system",
                    "content": "Summary attempt failed.",
                    "summary_audit": "summary_failed",
                }
            )
            raise

    async def _handle_calls(
        self,
        client: HarborTaskTools,
        state: ToolbeltState,
        calls: list[dict[str, Any]],
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
    ) -> bool:
        queued: list[dict[str, Any]] = []
        for index, call in enumerate(calls):
            function = cast(dict[str, Any], call["function"])
            name = function.get("name")
            arguments = function.get("arguments")
            if name == "final_answer":
                finalized = self._handle_final(call, state, active, raw)
                for skipped in [*queued, *calls[index + 1 :]]:
                    self._append_observation(
                        skipped, active, raw, "Tool call skipped after final_answer."
                    )
                if isinstance(finalized, str):
                    raise _TerminalStatusError(finalized)
                return finalized
            if isinstance(name, str) and name in META_TOOL_NAMES:
                if not isinstance(arguments, str):
                    self._append_observation(
                        call, active, raw, "Tool arguments must be a string."
                    )
                else:
                    self._append_tool_message(
                        call, active, raw, state.handle(name, arguments)
                    )
                continue
            queued.append(call)

        deferred: list[dict[str, Any]] = []
        try:
            for call in queued:
                deferred.extend(
                    await self._execute_domain(client, state, call, active, raw)
                )
        finally:
            active.extend(deepcopy(deferred))
            raw.extend(deepcopy(deferred))
        return False

    def _handle_final(
        self,
        call: dict[str, Any],
        state: ToolbeltState,
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
    ) -> bool | str:
        incomplete = state.incomplete_todos()
        if incomplete:
            details = ", ".join(
                f"'{todo['id']}' ({todo['status']})" for todo in incomplete
            )
            message = (
                "ERROR: Cannot submit final_answer with incomplete todos. "
                f"You have {len(incomplete)} incomplete task(s): {details}. "
                "Use todo_write to mark each as 'completed' or 'cancelled' first."
            )
            self._append_tool_message(call, active, raw, message)
            return False
        arguments = cast(dict[str, Any], call["function"]).get("arguments")
        try:
            answer, status = parse_final_answer(cast(str, arguments))
        except (TypeError, ValueError) as error:
            self._append_observation(call, active, raw, str(error))
            return False
        self._append_tool_message(call, active, raw, answer)
        return True if status == "completed" else status

    async def _execute_domain(
        self,
        client: HarborTaskTools,
        state: ToolbeltState,
        call: dict[str, Any],
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        function = cast(dict[str, Any], call["function"])
        name = function.get("name")
        arguments = function.get("arguments")
        if not isinstance(name, str):
            self._append_observation(call, active, raw, "Tool name must be a string.")
            return []
        if not isinstance(arguments, str):
            self._append_observation(
                call, active, raw, "Tool arguments must be a string."
            )
            return []
        if not state.contains(name):
            self._append_observation(
                call,
                active,
                raw,
                f"'{name}' not in toolbelt. Use toolbelt_add_tool first.",
            )
            return []
        try:
            parsed = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            self._append_observation(
                call, active, raw, "Tool arguments must be a valid JSON object."
            )
            return []
        if not isinstance(parsed, dict):
            self._append_observation(
                call, active, raw, "Tool arguments must be a valid JSON object."
            )
            return []
        result = await client.call_tool(name, parsed)
        immediate, deferred = mcp_result_messages(
            result, cast(str, call["id"]), name, self.model_name
        )
        limited = [limit_tool_result(message, self.model_name) for message in immediate]
        active.extend(deepcopy(limited))
        raw.extend(deepcopy(limited))
        return [limit_tool_result(message, self.model_name) for message in deferred]

    @staticmethod
    def _validate_call_envelope(calls: object) -> None:
        if not isinstance(calls, list):
            raise RuntimeError("Tool calls must be a list")
        identifiers: set[str] = set()
        for call in calls:
            if not isinstance(call, dict):
                raise RuntimeError("Each tool call must be an object")
            if not isinstance(call.get("function"), dict):
                raise RuntimeError("Each tool call function must be an object")
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise RuntimeError("Each tool call requires a nonempty string ID")
            if call_id in identifiers:
                raise RuntimeError("Tool call IDs must be unique within a response")
            identifiers.add(call_id)

    def _append_observation(
        self,
        call: dict[str, Any],
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
        error: str,
    ) -> None:
        content = json.dumps({"type": "tool_error", "error": error[:256]})
        self._append_tool_message(call, active, raw, content)

    @staticmethod
    def _append_tool_message(
        call: dict[str, Any],
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
        content: str,
    ) -> None:
        function = cast(dict[str, Any], call["function"])
        name = function.get("name")
        message = {
            "role": "tool",
            "tool_call_id": call["id"],
            "name": name if isinstance(name, str) else "unknown",
            "content": content,
        }
        active.append(deepcopy(message))
        raw.append(deepcopy(message))

    @staticmethod
    def _append_both(
        active: list[dict[str, Any]],
        raw: list[dict[str, Any]],
        message: dict[str, Any],
    ) -> None:
        active.append(deepcopy(message))
        raw.append(deepcopy(message))

    @staticmethod
    def _field(value: Any, name: str) -> Any:
        if isinstance(value, dict):
            return value.get(name)
        return getattr(value, name, None)

    @staticmethod
    def _message_dict(message: Any) -> dict[str, Any]:
        if isinstance(message, dict):
            result = deepcopy(message)
        elif hasattr(message, "model_dump"):
            result = message.model_dump(exclude_none=True)
        else:
            raise RuntimeError("Model response message must be an object")
        if not isinstance(result, dict):
            raise RuntimeError("Model response message must be an object")
        result["role"] = "assistant"
        return result

    @staticmethod
    def _text_content(content: object) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        return ""


__all__ = ["ArchipelagoReActToolbeltAgent"]
