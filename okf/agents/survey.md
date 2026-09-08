---
type: research
title: "Benchmark-native source survey"
description: "Bounded inventory of original source acquisitions, candidate agents, exclusions and unresolved review work."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/survey.json"
  - resource: "scripts/agents/inventory.py"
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
covers:
  - "okf/agents/survey.json"
---

# Benchmark-native source survey

The 2026-09-08 survey inspected 216 acquisition roots under the supplied `datasets/data` tree and the separate `datasets/arco` checkout. [survey.json](survey.json) records every detected root, metadata/revision availability, license-file paths, source counts, candidate paths and SHA256 fingerprints, pruned subtrees, exclusions and bounded-scan failures. It also records manual dispositions for the 25 candidate roots and upstream comparisons for Atlas and EnterpriseOps.

This is a completed **bounded acquisition-root survey**, not a claim that every line in every repository has been reviewed. Eight source families were inspected at concrete entrypoints and populate the 15 initial catalog records. The additional candidates below remain explicit follow-up work.

## Coverage and limits

| Result | Roots |
| --- | ---: |
| candidate requires semantic review | 25 |
| data or metadata only | 146 |
| excluded generated or vendor | 6 |
| excluded symlink | 1 |
| missing source metadata | 3 |
| source without agent filename candidate | 35 |

The scanner enumerates namespace/repository acquisition layouts plus standalone Git/project roots. It does not follow external symlinks. Source traversal stops after six levels, 1,000 directories or 4,000 source files per root, prunes named data/task/vendor/cache/secret trees, and fingerprints only candidate source files up to 2 MB. Full limits and each pruned path are retained in the ledger. Filenames alone cannot establish the absence of an agent loop; the 35 source roots without filename matches still require semantic review if their evaluation interfaces are to be integrated.

Three roots reached a bound: `data/Salesforce/UniDoc-Bench`, `data/github/hilbenchauthors/hil-bench` and `data/mercor/APEX-SWE`. Three acquisition roots lack usable source metadata: `data/cais/EnigmaEval`, `data/github/web-arena-x/webarena` and `data/mercor/apex-accounting-pr2`. These remain unresolved, rather than negative agent findings.

Explicit root exclusions are the converted `adapter:*` task collections, `harbor-registry`, `binary-audit-vendor` and the external `swe-explore-bench-repos` symlink. Dataset mirrors with no scanned source are retained as data/metadata records. Bundled Harbor agents, provider wrappers, graders and task baselines are distinguished in the semantic ledger.

## Candidate dispositions

| Acquisition root | Disposition | Evidence or next action |
| --- | --- | --- |
| `data/GAIR/AgencyBench` | task_fixture_candidate | Agent code appears inside an individual scenario's source repositories; distinguish task subject from benchmark evaluation harness before promotion. |
| `data/agents-last-exam` | cataloged | ale-claw |
| `data/frontier-cs/Frontier-CS` | task_fixture_candidate | Matches include task-specific game bots and model-evaluation harnesses; no standalone benchmark-wide LLM loop established. |
| `data/github/ASTAR123/KC-Bench` | followup_candidate | Reviewed src/kc/agent/llm_agent.py: policy-conditioned customer-service LLMAgent with stateful messages and tools. No root LICENSE found; inspect reuse terms and simulated-user lifecycle before catalog promotion. |
| `data/github/Analogy-AI/fm-bench` | cataloged | fm-bench-llm |
| `data/github/DeepSoftwareAnalytics/SWE-Gate` | existing_agent_configuration_and_followup | Reviewed inference README and agenthub/agent/agent.py: shared runtime supports mini/live SWE agent and DeepSWE/R2EGym scaffolds. Distinguish benchmark-specific behavior from imported scaffolds; image-transfer agent is dataset construction. |
| `data/github/Mercor-Intelligence/apex-evals` | environment_or_evaluator_candidate | Filename matches are ACE autograder, grounding pipeline and verification helpers; no evaluated model loop established by this bounded scan. |
| `data/github/Mercor-Intelligence/apex-swe` | followup_candidate | Reviewed integration/src/harness/multi_step_runner.py: multi-step LiteLLM/tool loop mixed with Docker lifecycle and evaluator. Extract agent behavior from lifecycle before adaptation. |
| `data/github/RUCKBReasoning/SpreadsheetBench-2` | bundled_existing_agent | SWE-agent is a bundled dependency; inspect benchmark-specific configuration changes before assigning another agent identity. |
| `data/github/ServiceNow/EnterpriseOps-Gym` | cataloged | enterpriseops-react, enterpriseops-planner-react, enterpriseops-decomposing-planner |
| `data/github/apexin-ai/ASI-Bench` | existing_agent_adapter_candidate | Matches are CLI, CodeWhale, Docker, Hermes and HTTP adapters; inspect for original behavior beyond interface wrappers. |
| `data/github/harbor-framework/terminal-bench` | task_fixture | Only match is a failing rubric test task; Harbor-native task repository, not a new custom harness. |
| `data/github/harbor-framework/terminal-bench-science` | task_fixture | Only match is a failing rubric test task; Harbor-native task repository, not a new custom harness. |
| `data/github/hilbenchauthors/hil-bench` | scan_incomplete | Bound reached while enumerating baseline Harbor task fixtures; finish source-only inspection before excluding custom agents. |
| `data/github/mitdbg/Kramabench` | cataloged | kramabench-dsguru, kramabench-smolagents |
| `data/github/scaleapi/DrugDiscoveryBench` | existing_agent_configuration | Reviewed scripts/harbor_agents.py: subclasses built-in ClaudeCode, Codex and GeminiCli solely to reuse installed CLI versions; these are installation policies, not new agent loops. |
| `data/github/scaleapi/lhaw` | existing_agent_configuration_and_followup | Reviewed agentcompany/openhands/main.py: task parallelization/configuration wrapper. Inspect underlying runtime changes and synthetic experiments before promoting variants. |
| `data/github/scaleapi/mcp-atlas` | cataloged | mcp-atlas-reference |
| `data/github/scaleapi/mcp-atlas-lhaw` | related_source_version | Related Atlas LHAW variant pinned independently; retain separately from mcp-atlas and compare loop/environment differences before merging identities. |
| `data/github/surge-ai/handbook` | cataloged | handbook-openhands |
| `data/github/xlang-ai/OSWorld-V2` | cataloged | osworld-reference |
| `data/github/zli12321/LHTB` | bundled_harbor_dependency | Matches include vendored Harbor adapters and native agents; deduplicate against pinned Harbor registry before considering benchmark modifications. |
| `data/mercor/APEX-SWE` | scan_incomplete | Bound reached in task subject repositories; observed react matches are frontend library files. Original benchmark source is separately surveyed under github/Mercor-Intelligence/apex-swe. |
| `data/zai-org/terminal-bench-2-verified` | task_fixture | Matches are task-provided baselines, not a benchmark-wide evaluated LLM loop. |
| `arco` | cataloged | archipelago-loop, archipelago-loop-truncated-tools, archipelago-react-toolbelt, archipelago-singleshot, archipelago-responses |

## Provenance reconciliation

The Atlas and Atlas-LHAW roots share the same upstream remote but have different local source histories/shapes; the ledger keeps both and marks their upstream duplication. They are not automatically merged into one runtime version.

Atlas acquisition metadata lacked a SHA. All 20 tracked blobs under `services/agent-harness/` and `LICENSE` matched the immutable GitHub tree at `f24ba3fb0bfa484c86acb28431fad6d7282455f9`. All 12 EnterpriseOps blobs under `orchestrators/`, `benchmark/`, `pyproject.toml` and `LICENSE` matched `271f2c357f763376997dfd16807fcde2474ae41b`. Both tree responses were untruncated. These comparisons establish reviewed component pins, not whole-archive equality.

ARCO's Git checkout was clean at the reviewed revision. Archive metadata records known modifications where available, including KramaBench's legal-data path adjustment. SHA256 candidate fingerprints preserve the inspected local bytes; an acquisition SHA alone does not establish an unmodified archive.

## Refresh and next review

Run [the read-only inventory script](../../scripts/agents/inventory.py) with the current data and ARCO roots, then review its emitted JSON against the maintained ledger. The script output contains raw discovery results; semantic dispositions and upstream comparisons are maintained deliberately. It performs no network fetches or source writes.

Prioritize KC-Bench's policy-conditioned LLMAgent and APEX-SWE's multi-step LiteLLM loop for the next original-agent review, then the SWE-Gate scaffold variants and LHAW-specific differences. Review license evidence and separate agent behavior from construction/evaluation runners before adding executable identities. See [the integration runbook](integration.md) for acceptance criteria.
