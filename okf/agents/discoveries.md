---
type: research
title: "Additional benchmark agent discoveries"
description: "Evidence, lineage, compatibility requirements and blockers from targeted source review beyond the initial adapter families."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "okf/agents/survey.json"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-08T18:00:00Z"
stale_after: "2026-12-08T18:00:00Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/survey.md"
  - "okf/agents/integration.md"
depends_on: []
implements: []
supersedes: []
covers:
  - "okf/agents/catalog.json"
  - "okf/agents/survey.json"
---

# Additional benchmark agent discoveries

The source review added eleven catalog entries beyond the initial adapter families. They are **discovered or blocked**, with no implied Harbor launch support. The [catalog](catalog.json) carries full acquisition revisions, upstream links, source entrypoints, runtime requirements and blockers. The [survey ledger](survey.json) additionally records exact local acquisition roots and SHA256 fingerprints of inspected files. Local paths below are relative to `/home/dave/HDD14TB/datasets/data/`.

This review read selected implementation entrypoints and source layouts. It did not execute these upstream agents, compare every fork to its parent, or establish whole-archive equality with acquisition revisions. Unknown code terms and missing revisions remain explicit blockers.

## Original loops and distinct source versions

| Catalog identity | Acquisition root | Behavior and Harbor boundary |
| --- | --- | --- |
| `apex-swe-integration` | `github/Mercor-Intelligence/apex-swe` | `integration/src/harness/multi_step_runner.py` combines a LiteLLM text-tool loop with terminal snapshots, optional todo state, XML completion, limits, Docker setup and grading. Preserve the decision loop and tools while Harbor takes ownership of sandbox lifecycle, cancellation, artifacts and verification. Root license is MIT. |
| `enterprisebench-react` | `github/ast-fri/EnterpriseBench` | `Evaluate/graph.py` builds explicit think/action/observe/clarify/final nodes and tool-argument correction. `Evaluate/client.py` wraps local benchmark tools. Supply equivalent tool schemas and task-specific service state; isolate the large provider dependency set and make model selection explicit. Root license is MIT. |
| `mcp-atlas-lhaw-python` | `github/scaleapi/mcp-atlas-lhaw` | `services/mcp_eval/mcp_completion/agent_eval.py` is a Python LiteLLM loop with MCP discovery, tool execution and usage accumulation. `user_tool.py` adds a simulated-user channel. This differs from the TypeScript Atlas harness and receives its own identity and pin. Root license is MIT. |
| `pathology-json-agent` | `yatin-superintelligence/blood-pathology-lims-environment` | `inference.py` maintains assistant/user history, parses JSON commands, drives OpenEnv steps and ends on environment completion or its 20-step cap. It also resets/retries certain environment failures, which must be preserved or explicitly adapted. The README declares CC-BY-4.0 for the dataset; code reuse terms are unresolved. |
| `digital-hospital-role-agent` | `yatin-superintelligence/digital-hospital-environment` | `inference.py` drives role episodes through HTTP with rolling context and phase summaries. Preserve role transitions, context retention, action parsing and termination. The README expressly licenses the dataset under CC-BY-4.0; code reuse terms are unresolved. |

APEX-SWE also contains an observability implementation in `observability/eval_runner/runner.py`. It uses Inspect's existing `react` loop with custom observability tools and prompts. Keep this configuration associated with APEX-SWE, but do not present it as the Integration loop or invent another original loop identity.

For Atlas LHAW, the simulator receives the original task and removed information. That privileged state belongs to a separate task-scoped simulator, exposed to the evaluated agent only through the declared `ask_user` contract. Simulator tokens and failures must remain distinct from evaluated-model accounting.

## Benchmark-specific variants and compositions

| Catalog identity | Acquisition root | Required distinction |
| --- | --- | --- |
| `kc-bench-llm` | `github/ASTAR123/KC-Bench` | README identifies tau2 ancestry; `pyproject.toml` still names tau2 and declares MIT. The LLMAgent supplies policy-conditioned message/tool state. Audit inherited notices and fork deltas, then bridge dual-control user/environment orchestration. Exclude `LLMGTAgent`: it receives expected resolution actions for simulator testing. |
| `swe-gate-scaffolds` | `github/DeepSoftwareAnalytics/SWE-Gate` | Stage 2 `agenthub/agent/agent.py` implements mini/live SWE, R2EGym and experimental OpenHands scaffold branches. Upstream documentation says the OpenHands branch diverges significantly. Treat each as a variant requiring its own parity evidence; Stage 1 image-transfer agents are dataset construction. No root license file was found. |
| `hil-bench-swe-agent` | `github/hilbenchauthors/hil-bench` | Bundled SWE-agent adds `SQLEnv` and an `ask_human` client keyed by task instance ID. Preserve the SQL runtime and task-scoped judge response contract. Audit the bundled fork's provenance and notices; no root license file was found. |
| `critpt-cortex-solver` | `github/CritPt-Benchmark/CritPt` | `cortex_solver` composes main/subproblem generation, optional parsing, cached outputs, and sequential or golden-context histories through Inspect. It is a custom solver composition, not a general autonomous loop. Declare evaluation mode explicitly; golden previous answers must not enter ordinary tasks. No root license file was found. |
| `aspi-agentdojo-pipeline` | `github/scaleapi/aspi` | `src/aspi/eval/runner.py` stages AgentDojo executions, clarification, injected follow-up messages and environment replay. The separate LiteLLM element is only a provider adapter. Preserve phase/state boundaries and keep simulator/attack/judge roles distinct from the evaluated model. No root license file was found. |

LHAW's `github/scaleapi/lhaw` acquisition mostly configures OpenHands and external SWE-agent experiments, adds simulated-user MCP and generates underspecified tasks. It does not justify duplicating those base agents. Its concrete Python Atlas runtime is represented by `mcp-atlas-lhaw-python` from the separate acquisition above.

## Harbor lifecycle variant: LHTB

`lhtb-continuation` represents a material harness change in `github/zli12321/LHTB`, not a new model loop. The root license is Apache-2.0. Its README and `harbor/skills/apply-lhtb-patches/PATCH.md` describe continuation after the model stops: run an interim verifier, provide only binary rejection if it has not fully passed, and resume until success or the task timeout.

Continuation depends on its paired verifier-isolation changes: freeze agent processes while hidden tests run, retain detailed interim artifacts only outside the agent environment, scrub exposed verifier files before resuming, and always thaw in failure paths. Diagnostic feedback mode is explicitly not benchmark-comparable. An ordinary `BaseAgent` wrapper cannot supply these guarantees; this needs a separate Harbor lifecycle implementation and compatibility review.

The acquisition's `.source.json` contains only a repository URL and clone time. No source SHA is recorded and there is no repository-local Git metadata. `git rev-parse` from this directory resolves the ancestor datasets repository, so that HEAD must **not** be used as an LHTB source revision. The catalog leaves the revision empty and blocks packaging until immutable source provenance is established.

## Acceptance before enabling any new entry

- Establish immutable source/dependency pins, compare the inspected component bytes to the pin, and resolve code reuse terms and inherited notices.
- Preserve prompts, tool contracts, message history, clarification boundaries, limits and termination; record any necessary adaptations in a family-specific runbook.
- Exercise multi-turn success, tool/model failure, timeout/cancellation, state reset and final artifacts with deterministic fixtures, including variant-specific behavior above.
- Run representative Harbor tasks for each declared pairing and variant; attach native traces, Harbor trajectories, usage and grader evidence. Discovery metadata alone never authorizes execution.

The [survey](survey.md) retains exclusions and remaining limits. In particular, external code repositories linked only by dataset READMEs, pruned archives, and undiffed inherited scaffolds are not claims of completed upstream semantic coverage.
