---
type: research
title: "OSWorld reference agent"
description: "Source evidence, compatibility requirements and integration status for OSWorld reference agent."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/xlang-ai/OSWorld-V2/blob/bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d/mm_agents/agent.py"
  - resource: "https://github.com/xlang-ai/OSWorld-V2/blob/bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d/mm_agents/prompts.py"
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

# OSWorld reference agent

The local OSWorld-V2 checkout and acquisition record identify `bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d`. The reference agent in `mm_agents/agent.py` consumes screenshots and accessibility representations and translates model responses into desktop actions. Other contributed implementations in `mm_agents` remain separate survey candidates until their dependencies and behavior are reviewed.

Acquisition notes explicitly say the gated OSWorld v2 task classes and assets are absent from the local mirror. Available source code is sufficient for static integration design, but does not establish a runnable benchmark.

Integration wave 4 needs a VM/QEMU desktop lifecycle bridge, task and asset access, a supported multimodal model route and representative grader execution. Preserve observation mode, accessibility filtering and action parsing. Catalog status remains blocked until these concrete prerequisites and runtime proof are satisfied.

The [prediction/action seam](../../packages/ge-core/src/ge_core/benchmark_agents/osworld.py) handles native prediction batches, action timing and terminal actions. An actual pinned `PromptAgent` fixture passes for `pyautogui` with screenshot observations and mocked model/desktop transports. The pinned `computer_13` constructor instead fails at `mm_agents/agent.py:286` with `KeyError: action_type` when formatting unescaped prompt braces. No speculative prompt patch was applied. The [environment contract](../../packages/ge-core/src/ge_core/benchmark_agents/osworld_README.md) documents both this upstream blocker and the missing task-owned desktop lifecycle; the helper is not a launchable Harbor adapter.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `osworld-reference` | OSWorld Reference Agent | blocked |

## Reviewed source entrypoints

- [mm_agents/agent.py](https://github.com/xlang-ai/OSWorld-V2/blob/bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d/mm_agents/agent.py)
- [mm_agents/prompts.py](https://github.com/xlang-ai/OSWorld-V2/blob/bf0ee4338c32cbbf817fd8473d0a5a9a601a0f6d/mm_agents/prompts.py)
