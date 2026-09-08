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

The acquired source exposes three orchestration strategies: ReAct, planner-ReAct and decomposing planner. The original [EnterpriseOps-Gym repository](https://github.com/ServiceNow/EnterpriseOps-Gym) was checked on 2026-09-08. Acquisition metadata omits a commit SHA, so the reviewed pin was recovered by comparing GitHub's immutable tree at `271f2c357f763376997dfd16807fcde2474ae41b` with the local archive: all 12 tracked blobs under `orchestrators/`, `benchmark/`, `pyproject.toml` and `LICENSE` matched. This verifies the reviewed orchestration/runtime files, not the entire archive.

ReAct loops until no tools are requested or the configured iteration limit is reached. Planner-ReAct first generates a plan, then augments the executor's task with it. Decomposing planner creates sequential subtasks, runs a distinct ReAct executor for each, forwards shared working memory, then aggregates results. These are benchmark-authored orchestration behaviors; the underlying LangChain messages and LLM client are dependencies.

Three Harbor adapters in `ge_core.benchmark_agents.enterpriseops` now invoke the unmodified upstream orchestrators in an isolated runtime. `install_enterpriseops.sh` fetches the exact revision and installs a version-locked runtime dependency set. Actual native subprocess probes against deterministic MCP/model HTTP fixtures exercise all three strategies, tool routing with existing database IDs, plan generation, sequential subtasks and shared memory. The adapter never creates or resets benchmark databases and never invokes grading.

The task supplies `system_prompt` and `gym_servers_config` containing `mcp_server_name`, `mcp_server_url` and an existing `database_id`. Optional gym credentials are referenced through `auth_token_env=GE_ENTERPRISEOPS_GYM_TOKEN_<NAME>` and delivered only in scoped environment values. Native options are accepted through `llm_options` and variant-specific `orchestrator_options`. The default `vllm` provider uses an explicit OpenAI-compatible endpoint; direct `openai`/`anthropic` providers reject custom endpoints because the pinned upstream constructors ignore them.

Native artifacts retain planner/subtask records and reported usage. Harbor ATIF preserves available conversations; decomposed event records are not presented as one fictional tool chain. Complete aggregate usage and representative benchmark/grader trials still need verification on a retained image and model route. All three bindings remain unavailable through API submission.

## Catalog identities

| Identifier | Name | Status |
| --- | --- | --- |
| `enterpriseops-react` | EnterpriseOps ReAct | adapting; unavailable |
| `enterpriseops-planner-react` | EnterpriseOps Planner ReAct | adapting; unavailable |
| `enterpriseops-decomposing-planner` | EnterpriseOps Decomposing Planner | adapting; unavailable |

## Reviewed source entrypoints

- [orchestrators/react.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/react.py)
- [orchestrators/base.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/base.py)
- [orchestrators/planner_react.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/planner_react.py)
- [orchestrators/decomposing_planner.py](https://github.com/ServiceNow/EnterpriseOps-Gym/blob/271f2c357f763376997dfd16807fcde2474ae41b/orchestrators/decomposing_planner.py)
