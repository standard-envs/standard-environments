"""Direct Harbor port of EnterpriseOps Gym's decomposing planner.
See ``PORTS.md`` for source attribution and intentional safety differences.
"""

# ruff: noqa: E501 -- Upstream prompt templates are preserved exactly.

from __future__ import annotations

import asyncio
import json
import logging
import sys
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any

import litellm
from harbor.models.task.config import MCPServerConfig
from litellm.exceptions import Timeout as LiteLLMTimeout

from ge_core.benchmark_agents.enterpriseops_decomposition import (
    Subtask,
    WorkingMemory,
    extract_json,
    parse_plan,
)
from ge_core.benchmark_agents.enterpriseops_react import (
    EnterpriseExecutionAudit,
    EnterpriseOpsReActAgent,
    _dictionary,
    _field,
    _reject_nonfinite_json_number,
    response_text,
)
from ge_core.benchmark_agents.model import Usage, scoped_model_kwargs
from ge_core.benchmark_agents.task_tools import HarborTaskTools, TaskToolError

DEFAULT_DECOMPOSITION_TEMPLATE = """You are a meta agent responsible for creating an execution plan and decomposing it into subtasks.

# Input Context

## System Policy (HIGHEST PRIORITY)
{system_policy}

## User Task
{user_task}

## Available Tools
{tools}

# Your Responsibilities

1. **Analyze the Task**: Understand what the user wants to accomplish
2. **Create Strategic Plan**: Develop a high-level approach
3. **Decompose into Subtasks**: Break the task into 2-5 logical subtasks

# Decomposition Guidelines

- Each subtask should be at a clean logical boundary
- Subtasks should be relatively independent but can depend on previous results
- Number of subtasks: Between 2 and 5 (choose based on complexity)
- Each subtask should have:
  * Clear objective
  * Specific tools it will likely use
  * Expected outcome
  * Dependencies on previous subtasks (if any)

# CRITICAL DEPENDENCY RULE

**Subtasks will be executed in sequential order (1, 2, 3, ...).** Therefore:

- A subtask can ONLY depend on subtasks with LOWER IDs
- Subtask 1 must have no dependencies (dependencies: [])
- Subtask 2 can only depend on [1] or []
- Subtask 3 can only depend on [1], [2], [1, 2], or []
- Subtask N can only depend on subtasks 1 through N-1

**NEVER create forward dependencies** (e.g., Subtask 2 depending on Subtask 3 is INVALID)

Order your subtasks logically so that information flows forward, not backward.

# Output Format

Provide your response in the following JSON structure:

```json
{{
  "strategic_plan": "High-level description of the overall approach",
  "rationale": "Why this decomposition makes sense",
  "subtasks": [
    {{
      "id": 1,
      "title": "Short title for the subtask",
      "description": "Detailed description of what this subtask should accomplish",
      "rationale": "Why this subtask is needed and its role in the overall plan",
      "dependencies": [],
      "required_tools": ["tool1", "tool2"],
      "expected_outcome": "What should be accomplished after this subtask"
    }},
    {{
      "id": 2,
      "title": "Next subtask",
      "description": "...",
      "rationale": "...",
      "dependencies": [1],
      "required_tools": ["tool3"],
      "expected_outcome": "..."
    }},
    {{
      "id": 3,
      "title": "Third subtask",
      "description": "...",
      "rationale": "...",
      "dependencies": [1, 2],
      "required_tools": ["tool4"],
      "expected_outcome": "..."
    }}
  ]
}}
```

**Example of VALID dependencies:**
- Subtask 1: dependencies: []
- Subtask 2: dependencies: [1]
- Subtask 3: dependencies: [1, 2]
- Subtask 4: dependencies: [3]
- Subtask 5: dependencies: [4]

**Example of INVALID dependencies (DO NOT DO THIS):**
- Subtask 2: dependencies: [3] ← WRONG! Can't depend on later subtask
- Subtask 1: dependencies: [2] ← WRONG! First subtask must have no dependencies

# Important Notes

- Dependencies: List the IDs of previous subtasks that this subtask needs information from
- Required Tools: List tools by their exact names as provided in the available tools
- Keep descriptions clear and actionable
- Each subtask should be executable by an independent agent with proper context
- The first subtask typically has no dependencies, later ones may depend on earlier results

Now, analyze the task and provide your structured plan."""

SUBTASK_PROMPT_TEMPLATE = """# Your Role
You are an executor agent responsible for completing a specific subtask within a larger multi-step plan.

# Your Subtask

**Title**: {title}

**Description**: {description}

**Why This Matters**: {rationale}

**Expected Outcome**: {expected_outcome}

# Shared Context

{memory}

Use this shared information as needed. Previous subtasks have already discovered this information.

# Your Task

Execute this subtask using the available tools. Follow these guidelines:

1. **Use the working memory**: Previous subtasks may have discovered relevant information
2. **Focus on this subtask only**: Don't try to solve the entire problem
3. **Use appropriate tools**: You have access to tools - use them as needed
4. **Be thorough**: Complete the subtask fully before finishing
5. **Adhere to system policies**: Always follow the system policies provided

# When You're Done

Once you've completed the subtask, provide a clear summary of what you accomplished and any key findings.

Ready? Begin executing your subtask now."""

EXTRACTION_PROMPT_TEMPLATE = """# Memory Extraction Task

You just completed the following subtask:

**Subtask**: {title}
**Description**: {description}
**Goal**: {expected_outcome}

## Actions You Took

{actions}

## Your Task

Based on your execution above, identify key information that should be saved to **working memory** for future subtasks to use.

### What to Extract

Extract information that answers questions like:
- What IDs or identifiers were discovered? (user_id, order_id, record_id, etc.)
- What records or entities were retrieved?
- What values were computed or calculated?
- What was the status or outcome of operations?
- What data was created, updated, or deleted?

### What NOT to Extract

- Temporary variables or intermediate calculations
- Tool names or execution metadata
- Redundant information already in working memory
- Overly detailed data that future subtasks won't need

### Output Format

Return a JSON object with descriptive keys and the discovered values:

```json
{{
  "user_id": 12345,
  "user_email": "john@example.com",
  "user_role": "admin",
  "permission_validated": true,
  "records_count": 42
}}
```

If there's nothing worth adding to memory, return: `{{}}`

**Provide only the JSON, no explanation.**"""


class EnterpriseOpsDecomposerAgent(EnterpriseOpsReActAgent):
    """Decompose and execute EnterpriseOps subtasks through one Harbor client."""

    CONFIG_DEFAULTS = {**EnterpriseOpsReActAgent.CONFIG_DEFAULTS, "max_iterations": 25}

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
        abort_on_subtask_failure: bool = False,
        extra_env: dict[str, str] | None = None,
        load_trajectory: str | Path | None = None,
        environment_logs_dir: PurePosixPath | None = None,
        **kwargs: Any,
    ) -> None:
        if type(abort_on_subtask_failure) is not bool:
            raise TypeError("abort_on_subtask_failure must be a boolean")
        super().__init__(
            logs_dir,
            model_name,
            logger,
            mcp_servers,
            skills_dir,
            system_prompt=system_prompt,
            agent_config_values=agent_config_values,
            orchestrator_extra_args=orchestrator_extra_args,
            extra_env=extra_env,
            load_trajectory=load_trajectory,
            environment_logs_dir=environment_logs_dir,
            **kwargs,
        )
        self.abort_on_subtask_failure = abort_on_subtask_failure

    @staticmethod
    def name() -> str:
        return "enterpriseops-decomposing-planner"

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
            self._record_message(transcript, message, phase="input")
        return messages

    async def _run_policy(
        self,
        client: HarborTaskTools,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> None:
        strategic_plan = ""
        subtasks: list[Subtask] = []
        outcomes: list[dict[str, Any]] = []
        memory = WorkingMemory()
        failed_subtasks: set[int] = set()
        decision_count = 0
        conversation_records = 0
        executed_subtasks = 0
        try:
            strategic_plan, subtasks = await self._plan(
                messages[0]["content"], messages[1]["content"], tools, usage, transcript
            )
            for subtask in subtasks:
                audit = EnterpriseExecutionAudit()
                failed_dependencies = sorted(
                    set(subtask.dependencies).intersection(failed_subtasks)
                )
                if failed_dependencies:
                    identifiers = ", ".join(map(str, failed_dependencies))
                    error = RuntimeError(
                        f"skipped due to failed dependencies: {identifiers}"
                    )
                    outcomes.append(self._failed_outcome(subtask, error, audit, 0))
                    failed_subtasks.add(subtask.id)
                    continue
                history = self._subtask_history(subtask, memory)
                executed_subtasks += 1
                for message in history:
                    self._record_message(
                        transcript, message, phase=f"subtask:{subtask.id}"
                    )
                start = len(transcript)
                try:
                    summary = await self._execute_history(
                        history,
                        tools,
                        client,
                        usage,
                        transcript,
                        phase=f"subtask:{subtask.id}",
                        audit=audit,
                    )
                except asyncio.CancelledError:
                    conversation_length = len(transcript) - start
                    outcomes.append(
                        self._failed_outcome(
                            subtask,
                            RuntimeError("subtask execution cancelled"),
                            audit,
                            conversation_length,
                        )
                    )
                    failed_subtasks.add(subtask.id)
                    decision_count += audit.decision_count
                    conversation_records += conversation_length
                    raise
                except (TimeoutError, LiteLLMTimeout, TaskToolError) as error:
                    conversation_length = len(transcript) - start
                    outcomes.append(
                        self._failed_outcome(subtask, error, audit, conversation_length)
                    )
                    failed_subtasks.add(subtask.id)
                    decision_count += audit.decision_count
                    conversation_records += conversation_length
                    raise
                except Exception as error:
                    conversation_length = len(transcript) - start
                    outcomes.append(
                        self._failed_outcome(subtask, error, audit, conversation_length)
                    )
                    failed_subtasks.add(subtask.id)
                    decision_count += audit.decision_count
                    conversation_records += conversation_length
                    if self.abort_on_subtask_failure:
                        break
                    continue
                except BaseException:
                    decision_count += audit.decision_count
                    conversation_records += len(transcript) - start
                    raise
                else:
                    conversation_length = len(transcript) - start
                    decision_count += audit.decision_count
                    conversation_records += conversation_length
                try:
                    updates = await self._extract_memory(
                        subtask, history, audit, usage, transcript
                    )
                except asyncio.CancelledError:
                    outcomes.append(
                        self._failed_outcome(
                            subtask,
                            RuntimeError("memory extraction cancelled"),
                            audit,
                            conversation_length,
                        )
                    )
                    failed_subtasks.add(subtask.id)
                    raise
                except (TimeoutError, LiteLLMTimeout, TaskToolError) as error:
                    outcomes.append(
                        self._failed_outcome(subtask, error, audit, conversation_length)
                    )
                    failed_subtasks.add(subtask.id)
                    raise
                except Exception as error:
                    extraction_error = RuntimeError(
                        f"memory extraction failed: {error}"
                    )
                    outcomes.append(
                        self._failed_outcome(
                            subtask, extraction_error, audit, conversation_length
                        )
                    )
                    failed_subtasks.add(subtask.id)
                    if self.abort_on_subtask_failure:
                        break
                    continue
                if updates:
                    memory.update(subtask.id, subtask.title, updates, summary)
                outcomes.append(
                    self._successful_outcome(
                        subtask, summary, updates, audit, conversation_length
                    )
                )
            if len(outcomes) != len(subtasks) or not all(
                outcome["success"] for outcome in outcomes
            ):
                raise RuntimeError(
                    "EnterpriseOps decomposing planner did not complete every planned subtask"
                )
        finally:
            primary = sys.exception()
            aggregation = {
                "role": "assistant",
                "content": self._generate_final_output(
                    outcomes, complete=len(outcomes) == len(subtasks)
                ),
                "strategic_plan": strategic_plan,
                "subtasks": [subtask.to_dict() for subtask in subtasks],
                "subtask_outcomes": deepcopy(outcomes),
                "working_memory": memory.get_all(),
                "memory_history": deepcopy(memory.history),
                "counters": {
                    "planned_subtasks": len(subtasks),
                    "executed_subtasks": executed_subtasks,
                    "successful_subtasks": sum(
                        1 for outcome in outcomes if outcome["success"]
                    ),
                    "decision_count": decision_count,
                    "conversation_records": conversation_records,
                },
            }
            try:
                self._record_message(transcript, aggregation, phase="aggregation")
            except Exception as evidence_error:
                if primary is not None:
                    primary.add_note(
                        f"Aggregation evidence recording also failed: {evidence_error!r}"
                    )
                    raise primary from evidence_error
                raise

    async def _plan(
        self,
        system_prompt: str,
        instruction: str,
        tools: list[dict[str, Any]],
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> tuple[str, list[Subtask]]:
        prompt = DEFAULT_DECOMPOSITION_TEMPLATE.format(
            system_policy=system_prompt,
            user_task=instruction,
            tools=self._tool_lines(tools),
        )
        request = {"role": "user", "content": prompt}
        planning_messages = [deepcopy(request)]
        model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
        parse_error: Exception | None = None
        completion_error: Exception | None = None
        self._record_message(transcript, request, phase="planning")
        for attempt in range(3):
            usage.begin_call()
            try:
                response = await litellm.acompletion(
                    **{
                        "model": self.model_name,
                        "messages": deepcopy(planning_messages),
                        "timeout": self.llm_response_timeout,
                        "num_retries": 0,
                        **model_kwargs,
                        **self.orchestrator_extra_args,
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                parse_error = error
                completion_error = error
                self._record_malformed_response(
                    transcript, phase="planning", error=error
                )
                if attempt < 2:
                    await asyncio.sleep(1)
                    continue
                break
            completion_error = None
            usage.record(response)
            try:
                message = self._response_message(response, "planning")
            except Exception as error:
                self._record_malformed_response(
                    transcript, phase="planning", error=error
                )
                parse_error = error
                if attempt < 2:
                    await asyncio.sleep(1)
                    continue
                break
            self._record_message(transcript, message, phase="planning")
            retained_message = deepcopy(message)
            retained_message.pop("tool_calls", None)
            retained_content = retained_message.get("content")
            if isinstance(retained_content, str) and retained_content.strip():
                planning_messages.append(retained_message)
            try:
                if message.get("tool_calls") not in (None, []):
                    raise ValueError(
                        "EnterpriseOps decomposer planner emitted tool calls"
                    )
                result = parse_plan(response_text(message))
            except Exception as error:
                parse_error = error
                if attempt < 2:
                    feedback = {
                        "role": "user",
                        "content": (
                            "The previous plan was invalid: "
                            f"{str(error)[:256]}. Return a corrected plan as JSON."
                        ),
                    }
                    planning_messages.append(feedback)
                    self._record_message(transcript, feedback, phase="planning")
                    await asyncio.sleep(1)
                    continue
                break
            return result
        if completion_error is not None:
            raise completion_error
        raise ValueError(
            "Failed to parse structured plan after 3 attempts"
        ) from parse_error

    async def _extract_memory(
        self,
        subtask: Subtask,
        messages: list[dict[str, Any]],
        audit: EnterpriseExecutionAudit,
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> dict[str, Any]:
        actions = self._action_summary(audit.tool_results)
        prompt = EXTRACTION_PROMPT_TEMPLATE.format(
            title=subtask.title,
            description=subtask.description,
            expected_outcome=subtask.expected_outcome,
            actions=actions,
        )
        request = {"role": "user", "content": prompt}
        extraction_messages = deepcopy(messages) + [deepcopy(request)]
        self._record_message(transcript, request, phase=f"extraction:{subtask.id}")
        model_kwargs = scoped_model_kwargs(self.model_name, self.extra_env)
        for attempt in range(3):
            usage.begin_call()
            try:
                response = await litellm.acompletion(
                    **{
                        "model": self.model_name,
                        "messages": deepcopy(extraction_messages),
                        "timeout": self.llm_response_timeout,
                        "num_retries": 0,
                        **model_kwargs,
                        **self.orchestrator_extra_args,
                    }
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._record_malformed_response(
                    transcript, phase=f"extraction:{subtask.id}", error=error
                )
                if attempt == 2:
                    raise
                await asyncio.sleep(1)
                continue
            break
        usage.record(response)
        try:
            message = self._response_message(response, "extraction")
        except Exception as error:
            self._record_malformed_response(
                transcript, phase=f"extraction:{subtask.id}", error=error
            )
            raise
        self._record_message(transcript, message, phase=f"extraction:{subtask.id}")
        try:
            if message.get("tool_calls") not in (None, []):
                raise ValueError("EnterpriseOps memory extractor emitted tool calls")
            updates = json.loads(
                extract_json(response_text(message)),
                parse_constant=_reject_nonfinite_json_number,
            )
        except (json.JSONDecodeError, RuntimeError, ValueError):
            raise
        if not isinstance(updates, dict):
            raise ValueError("EnterpriseOps memory extraction must be a JSON object")
        if self._contains_nonfinite_number(updates):
            raise ValueError(
                "EnterpriseOps memory extraction must contain finite numbers"
            )
        return updates

    def _subtask_history(
        self, subtask: Subtask, memory: WorkingMemory
    ) -> list[dict[str, Any]]:
        return [
            {"role": "system", "content": self.system_prompt or ""},
            {
                "role": "user",
                "content": SUBTASK_PROMPT_TEMPLATE.format(
                    title=subtask.title,
                    description=subtask.description,
                    rationale=subtask.rationale,
                    expected_outcome=subtask.expected_outcome,
                    memory=memory.to_prompt_string(),
                ),
            },
        ]

    @staticmethod
    def _response_message(response: Any, phase: str) -> dict[str, Any]:
        choices = _field(response, "choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError(f"EnterpriseOps {phase} model response has no choices")
        message = _dictionary(_field(choices[0], "message"))
        message.setdefault("role", "assistant")
        return message

    @classmethod
    def _record_malformed_response(
        cls,
        transcript: list[dict[str, Any]],
        *,
        phase: str,
        error: Exception,
    ) -> None:
        cls._record_message(
            transcript,
            {
                "role": "assistant",
                "content": "",
                "response_error": str(error)[:256],
            },
            phase=phase,
        )

    @staticmethod
    def _tool_lines(tools: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict) or not isinstance(
                function.get("name"), str
            ):
                raise ValueError("Malformed EnterpriseOps tool definition")
            lines.append(
                f"- {function['name']}: {function.get('description', 'No description')}"
            )
        return "\n".join(lines)

    @staticmethod
    def _action_summary(tool_results: list[dict[str, Any]]) -> str:
        if not tool_results:
            return "No tool calls made"
        return "\n".join(
            f"- Called {entry['name']}: "
            f"{'✗ Error' if isinstance(entry['result'], dict) and (entry['result'].get('isError') is True or entry['result'].get('type') == 'tool_error') else '✓ Success'}"
            for entry in tool_results
        )

    @staticmethod
    def _failed_outcome(
        subtask: Subtask,
        error: Exception,
        audit: EnterpriseExecutionAudit,
        conversation_length: int,
    ) -> dict[str, Any]:
        detail = str(error)
        return {
            "subtask_id": subtask.id,
            "title": subtask.title,
            "success": False,
            "summary": f"Error during execution: {detail}",
            "structured_output": {},
            "tools_used": list(
                dict.fromkeys(item["name"] for item in audit.tool_results)
            ),
            "conversation_length": conversation_length,
            "decision_count": audit.decision_count,
            "error": detail,
        }

    @staticmethod
    def _successful_outcome(
        subtask: Subtask,
        summary: str,
        updates: dict[str, Any],
        audit: EnterpriseExecutionAudit,
        conversation_length: int,
    ) -> dict[str, Any]:
        return {
            "subtask_id": subtask.id,
            "title": subtask.title,
            "success": True,
            "summary": summary,
            "structured_output": deepcopy(updates),
            "tools_used": list(
                dict.fromkeys(item["name"] for item in audit.tool_results)
            ),
            "conversation_length": conversation_length,
            "decision_count": audit.decision_count,
            "error": None,
        }

    @staticmethod
    def _generate_final_output(
        outcomes: list[dict[str, Any]], *, complete: bool = True
    ) -> str:
        parts = ["# Orchestrated Execution Summary\n"]
        for outcome in outcomes:
            status = "✓" if outcome["success"] else "✗"
            parts.append(
                f"\n## {status} Subtask {outcome['subtask_id']}: {outcome['title']}"
            )
            parts.append(f"\n{outcome['summary']}\n")
            if outcome["error"]:
                parts.append(f"**Error**: {outcome['error']}\n")
        if complete and outcomes and all(outcome["success"] for outcome in outcomes):
            parts.append(f"\n## Final Result\n\n{outcomes[-1]['summary']}")
        elif outcomes:
            parts.append(
                "\n## Final Result\n\nExecution incomplete: one or more subtasks "
                "failed or were skipped."
            )
        return "\n".join(parts)
