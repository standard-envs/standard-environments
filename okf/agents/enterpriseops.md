---
type: research
title: "EnterpriseOps orchestrators"
description: "Source evidence, compatibility requirements and integration status for EnterpriseOps orchestrators."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/react.py"
  - resource: "https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/base.py"
  - resource: "https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/planner_react.py"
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

# EnterpriseOps orchestrators

The acquired source exposes three orchestration strategies: ReAct, planner-ReAct and decomposing planner. The original [EnterpriseOps-Gym repository](https://github.com/ServiceNow/EnterpriseOps-Gym) was checked on 2026-09-08. Acquisition metadata omits a commit SHA, so the reviewed pin was recovered by comparing GitHub's immutable tree at `271f2c357f763376997dfd16807fcde2474ae41b` with the local archive: all 12 tracked blobs under `orchestrators/`, `benchmark/`, `pyproject.toml` and `LICENSE` matched. This verifies the reviewed orchestration/runtime files, not the entire archive. Harbor adaptation and runtime proof remain pending.

ReAct loops until no tools are requested or the configured iteration limit is reached. Planner-ReAct first generates a plan, then augments the executor's task with it. Decomposing planner creates sequential subtasks, runs a distinct ReAct executor for each, forwards shared working memory, then aggregates results. These are benchmark-authored orchestration behaviors; the underlying LangChain messages and LLM client are dependencies.

Integration wave 2 must preserve gym-server tool routing, system policy, planner and executor settings, memory and aggregation. Account for planner, subtask and aggregation model usage together while retaining the component traces. Bridge task MCP servers and verifier state through Harbor using the reviewed source pin.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `enterpriseops-react` | EnterpriseOps ReAct | discovered |
| `enterpriseops-planner-react` | EnterpriseOps Planner ReAct | discovered |
| `enterpriseops-decomposing-planner` | EnterpriseOps Decomposing Planner | discovered |

## Reviewed source entrypoints

- [orchestrators/react.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/react.py)
- [orchestrators/base.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/base.py)
- [orchestrators/planner_react.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/planner_react.py)
- [orchestrators/decomposing_planner.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/decomposing_planner.py)
