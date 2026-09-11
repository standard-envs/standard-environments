"""Direct Harbor port of EnterpriseOps Gym's planner-guided ReAct policy.
See ``PORTS.md`` for source attribution and intentional interface limits.
"""

# ruff: noqa: E501 -- Upstream prompt templates are preserved exactly.

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from ge_core.benchmark_agents.enterpriseops_react import (
    EnterpriseOpsReActAgent,
    response_text,
)
from ge_core.benchmark_agents.model import Usage

DEFAULT_PLANNING_TEMPLATE = """You are an enterprise planning agent responsible for creating high-level execution plans. Your role is to analyze the task context and provide strategic guidance for a downstream executor agent.

# Input Context

## System Policy (HIGHEST PRIORITY)
{system_policy}

## User Task
{user_task}

## Available Tools
{tools}

# Planning Instructions

Analyze the above context and create a comprehensive execution plan that addresses the following dimensions:

## 1. User Intent & Tool Alignment
- What is the user trying to accomplish? Identify the core intent beyond the literal request.
- Which tools are most relevant for achieving this intent?
- How should the tools be sequenced or combined to accomplish the goal?

## 2. System Policy Compliance
- Which system policies are relevant to this task?
- Are there any conflicts between the user task and system policies?
- If conflicts exist, how should the executor prioritize system policies over user requests?
- What constraints or guardrails must be maintained throughout execution?

## 3. Risk Assessment & Side Effects
- Are there potential side effects of executing this plan on the broader system?
- Does the system policy require any specific handling or additional considerations (such as database integrity etc)?

# Output Format

Provide your plan in the following structure:

**INTENT ANALYSIS:**
[Describe the core user intent and how it maps to the available tools]

**RELEVANT POLICIES:**
[List applicable system policies and any policy conflicts with the user request]

**EXECUTION STRATEGY:**
[Provide a high-level plan of attack with key steps, tool usage, and decision points]

**RISK MITIGATION:**
[Identify potential side effects and safety measures the executor should observe]

**CRITICAL NOTES:**
[Any additional constraints, priorities, or important considerations]

Remember: This is a strategic plan, not a detailed execution trace. The executor agent will explore the environment and make tactical decisions while following this plan."""

ENHANCED_USER_MESSAGE_TEMPLATE = """# Original Task
{user_task}

# Strategic Plan (from Meta Agent)
{plan}

Please execute the task following the strategic plan above. Use the available tools to accomplish the user's request while adhering to the system policy and the guidance provided in the plan."""


class EnterpriseOpsPlannerReActAgent(EnterpriseOpsReActAgent):
    """Plan once, then run EnterpriseOps ReAct through Harbor task MCP."""

    @staticmethod
    def name() -> str:
        return "enterpriseops-planner-react"

    async def _initial_messages(
        self,
        instruction: str,
        tools: list[dict[str, Any]],
        usage: Usage,
        transcript: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        prompt = DEFAULT_PLANNING_TEMPLATE.format(
            system_policy=self.system_prompt or "",
            user_task=instruction,
            tools=json.dumps(self._planner_tools(tools), indent=2),
        )
        planner_message = {"role": "user", "content": prompt}
        self._record_message(transcript, planner_message, phase="planning")
        response = await self._complete([planner_message], None, usage)
        self._record_message(transcript, response, phase="planning")

        if response.get("tool_calls") not in (None, []):
            raise RuntimeError("EnterpriseOps planner must not emit tool calls")
        plan = response_text(response)
        if not plan.strip():
            raise RuntimeError("EnterpriseOps planner requires a nonblank plan")

        enhanced_instruction = ENHANCED_USER_MESSAGE_TEMPLATE.format(
            user_task=instruction,
            plan=plan,
        )
        return await super()._initial_messages(
            enhanced_instruction, tools, usage, transcript
        )

    @staticmethod
    def _planner_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        descriptors: list[dict[str, Any]] = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict):
                raise ValueError("Malformed EnterpriseOps tool definition")
            name = function.get("name")
            parameters = function.get("parameters")
            if not isinstance(name, str) or not isinstance(parameters, dict):
                raise ValueError("Malformed EnterpriseOps tool definition")
            descriptors.append(
                {
                    "name": name,
                    "description": function.get("description"),
                    "inputSchema": deepcopy(parameters),
                }
            )
        return descriptors
