---
type: research
title: "FM-Bench LLMAgent"
description: "Source evidence, compatibility requirements and integration status for FM-Bench LLMAgent."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/Analogy-AI/fm-bench/blob/271323ba6b70f9295b4cbd30923c80b0202c71ce/runner/llm_agent.py"
  - resource: "https://github.com/Analogy-AI/fm-bench/blob/271323ba6b70f9295b4cbd30923c80b0202c71ce/runner/memory.py"
  - resource: "https://github.com/Analogy-AI/fm-bench/blob/271323ba6b70f9295b4cbd30923c80b0202c71ce/runner/costs.py"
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

# FM-Bench LLMAgent

Acquisition metadata pins the FM-Bench source to `271323ba6b70f9295b4cbd30923c80b0202c71ce`. The `LLMAgent` creates a fresh conversation for each game decision stop, uses game tools through the provider adapter, and retrieves notebook memory. The `advance` tool ends a stop; the outer game loop performs the state advance.

The spend cap is evaluated after response tool calls are executed and logged. A cap hit must preserve committed work before the game settles or suspends according to the selected mode. Generic Harbor step counts cannot replace these game-specific boundaries. Heuristic, oracle and random baselines are source evidence for comparison, not new model harness identities.

Integration wave 3 needs a game lifecycle bridge, persistent state and notebook artifacts, and explicit model-price configuration. Acceptance requires comparing decision-stop transitions and spend-cap behavior against the pinned source. No Harbor runtime proof has been recorded.

The [native execution seam](../../packages/ge-core/src/ge_core/benchmark_agents/fm_bench.py) preserves frozen settings, resume checks, recorder output and committed actions at the spend cap. Its actual native Game/LLMAgent/RunRecorder fixture passes with a mocked model transport. This is not a Harbor `BaseAgent`: the [environment contract](../../packages/ge-core/src/ge_core/benchmark_agents/fm_bench_README.md) still requires a task-owned game factory, pinned runtime, snapshot ownership and verifier integration.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `fm-bench-llm` | FM-Bench LLMAgent | blocked |

## Reviewed source entrypoints

- [runner/llm_agent.py](https://github.com/Analogy-AI/fm-bench/blob/271323ba6b70f9295b4cbd30923c80b0202c71ce/runner/llm_agent.py)
- [runner/memory.py](https://github.com/Analogy-AI/fm-bench/blob/271323ba6b70f9295b4cbd30923c80b0202c71ce/runner/memory.py)
- [runner/costs.py](https://github.com/Analogy-AI/fm-bench/blob/271323ba6b70f9295b4cbd30923c80b0202c71ce/runner/costs.py)
