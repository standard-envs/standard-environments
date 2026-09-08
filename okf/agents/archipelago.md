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
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_truncated_tools_agent/main.py"
  - resource: "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/main.py"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-08T18:00:00Z"
stale_after: "2026-12-08T18:00:00Z"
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

## Reviewed source entrypoints

- [loop_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py)
- [loop_truncated_tools_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_truncated_tools_agent/main.py)
- [react_toolbelt_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/main.py)
- [react_toolbelt_agent/tools.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/tools.py)
- [react_toolbelt_agent/resum.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/react_toolbelt_agent/resum.py)
- [singleshot_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/singleshot_agent/main.py)
- [responses_agent/main.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/responses_agent/main.py)
- [responses_agent/conversion.py](https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/responses_agent/conversion.py)
