---
type: research
title: "Archipelago agents"
description: "Source evidence, compatibility requirements and integration status for Archipelago agents."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_recovery.py"
  - resource: "okf/agents/implementation-status.md"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_truncated_tools_agent/main.py"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/main.py"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-08T21:10:00Z"
stale_after: "2026-12-08T21:10:00Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/integration.md"
depends_on: []
implements: []
supersedes: []
---

# Archipelago agents

The local source checkout is pinned at `5782671c5bfefb154fd13210b21705feb29e38f0`; a Git status check reported no local changes. The five implementations are separate catalog identities because their stopping rules and context behavior differ. The upstream registry imports Loop, Truncated Tools Loop, ReAct Toolbelt and Singleshot. Responses exists in source but requires an explicit GE binding.

Loop stops when the model returns no tool calls. Truncated Tools Loop changes the tool results presented to subsequent turns. ReAct Toolbelt uses dynamic discovery and an explicit `final_answer` tool, requires todos to be completed or cancelled, and summarizes context through ReSum. Singleshot and Responses each issue a single provider request; Responses may use provider-hosted tools but does not implement a local multi-turn MCP loop.

Integration wave 1 must preserve the pinned runner models, configured prompts, MCP names, timeouts, budgets, toolbelt state and upstream trajectory. Keep the Python 3.13 runner isolated from the Harbor worker. Catalog status is `adapting` until packaged runtime and representative trial evidence exist.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `archipelago-loop` | Archipelago Loop | adapting |
| `archipelago-loop-truncated-tools` | Archipelago Truncated Tools Loop | adapting |
| `archipelago-react-toolbelt` | Archipelago ReAct Toolbelt | adapting |
| `archipelago-singleshot` | Archipelago Singleshot | adapting |
| `archipelago-responses` | Archipelago Responses | adapting |

## Sampled trials and explicit recovery mode

Sampled Harbor runs now cover Loop on Handbook and APEX-Accounting, and
Truncated Tools on Handbook. Their results and limitations are maintained in
the [implementation checkpoint](implementation-status.md); a completed trial
is not necessarily a benchmark pass or broad API launch approval.

Loop and Truncated Tools expose an optional GE compatibility policy,
`tool_call_recovery=true`, for Chat Completions. It withholds an entire response
containing malformed tool arguments and asks the model to regenerate, at most
twice. It never repairs a proposed command or executes a rejected sibling call.
The default remains upstream-faithful. Recovery-enabled results are explicitly
labelled in native JSON, ATIF extras and Harbor agent metadata, with rejected
response usage retained. Native token/cost budgets and non-default accounting
modes are incompatible with this policy; use gateway and outer runtime limits.
See the [runtime contract](../../packages/ge-core/src/ge_core/benchmark_agents/README.md)
for exact behavior and constraints. No catalog identity is promoted by this option.

## Reviewed source entrypoints

- [loop_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py)
- [loop_truncated_tools_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_truncated_tools_agent/main.py)
- [react_toolbelt_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/main.py)
- [react_toolbelt_agent/tools.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/tools.py)
- [react_toolbelt_agent/resum.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/resum.py)
- [singleshot_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/singleshot_agent/main.py)
- [responses_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/responses_agent/main.py)
- [responses_agent/conversion.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/responses_agent/conversion.py)
