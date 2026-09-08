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

The 2026-09-08 inventory enumerated 216 acquisition roots under the supplied `datasets/data` tree and the separate `datasets/arco` checkout. [survey.json](survey.json) records every detected root, acquisition revision availability, license-file paths, bounded source counts, candidate paths/fingerprints, pruned subtrees and exclusions.

A follow-up source review inspected selected entrypoints and directory layouts for 52 roots, including all 35 source roots that had no agent filename match. Those reviews now carry exact inspected paths and SHA256 fingerprints. Earlier dispositions remain for the other candidate roots. The [catalog](catalog.json) now includes 26 records: the initial 15 entries and 11 additional discovered/blocked entries described in [discoveries.md](discoveries.md).

This establishes acquisition-root coverage and targeted entrypoint review. It does not establish complete semantic coverage of every original upstream repository, every inherited fork delta, or every pruned subtree. Reviewed entrypoints are not runtime validation.

## Raw inventory coverage and limits

| Scanner result | Roots |
| --- | ---: |
| candidate requires semantic review | 25 |
| data or metadata only | 146 |
| excluded generated or vendor | 6 |
| excluded symlink | 1 |
| missing source metadata | 3 |
| source without agent filename candidate | 35 |

These are immutable results of the original bounded scanner, not current semantic-review status. Each repository's separate `semantic_review` records later interpretation. Changing the classification never erases the original scan limits or candidate fingerprints.

The scanner enumerates namespace/repository acquisition layouts plus standalone Git/project roots. It does not follow external symlinks. Traversal stops after six levels, 1,000 directories or 4,000 source files per root, prunes named data/task/vendor/cache/secret trees, and fingerprints candidate source files up to 2 MB. Full limits and each pruned path remain in the ledger.

Three original scans reached a bound. Targeted follow-up found:

- `data/Salesforce/UniDoc-Bench`: root/README describe document QA data, images and PDF archives. Those archives and large asset subtrees were not reviewed for embedded code.
- `data/github/hilbenchauthors/hil-bench`: narrow inspection of `SWE-agent/` found SQL and `ask_human` modifications hidden behind the large task fixture tree; the variant is now cataloged with provenance/runtime blockers.
- `data/mercor/APEX-SWE`: root/README identify the task archive and explicitly link the separately acquired `github/Mercor-Intelligence/apex-swe` evaluation source. Task subject repositories are not new harness identities.

Three roots still lack source acquisition metadata: EnigmaEval contains dataset files and links an external simple-evals repository; the WebArena directory contains only an incomplete environment archive; APEX Accounting contains task/world data. These are unresolved source acquisitions, not evidence that their upstream projects have no agent implementations.

Explicit exclusions remain converted `adapter:*` task collections, `harbor-registry`, `binary-audit-vendor` and the external `swe-explore-bench-repos` symlink. Dataset mirrors with no scanned source remain data/metadata records. Bundled agents, provider wrappers, construction/evaluation runners and task baselines are distinguished below.

## Candidate-root dispositions

| Acquisition root | Semantic disposition | Evidence / finding |
| --- | --- | --- |
| `data/GAIR/AgencyBench` | task_fixture | scenario5/description.json explicitly asks the evaluated agent to implement the deep-research-agent files. These source matches are the task subject, not AgencyBench's evaluation harness. |
| `data/agents-last-exam` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/frontier-cs/Frontier-CS` | task_fixture | nanoslm harness/runner.py trains and scores agent-submitted model.py; generals game bots are task baseline assets. No benchmark-wide evaluated LLM loop established. |
| `data/github/ASTAR123/KC-Bench` | benchmark_agent_variant | LLMAgent retains policy-conditioned stateful messages and tool calls; README explicitly derives from tau2 and pyproject remains tau2/MIT. LLMGTAgent receives expected actions and is simulator validation only, not a fair evaluated variant. |
| `data/github/Analogy-AI/fm-bench` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/github/DeepSoftwareAnalytics/SWE-Gate` | benchmark_scaffold_variants | Stage 2 Agent implements mini/live SWE, r2egym and experimental OpenHands scaffold branches; README warns OpenHands significantly diverges upstream. Stage 1 image-transfer agent is construction and excluded. |
| `data/github/Mercor-Intelligence/apex-evals` | provider_grounding_and_evaluator | ACE make-grounded-call.py invokes configured model provider then grounding/autograding pipeline; evaluated response harness exists but original iterative agent loop was not established. |
| `data/github/Mercor-Intelligence/apex-swe` | original_agent_loop_and_existing_solver_configuration | Integration MultiStepRunner owns a LiteLLM text-tool loop, XML completion, terminal state and todo. Observability eval_runner uses Inspect react with benchmark tools/prompts, a configuration variant of Inspect rather than the same loop. |
| `data/github/RUCKBReasoning/SpreadsheetBench-2` | existing_agent_configuration | README invokes bundled SWE-agent using config/spreadsheet.yaml and spreadsheet Docker image. Benchmark-specific runtime modifications beyond configuration have not been diffed upstream. |
| `data/github/ServiceNow/EnterpriseOps-Gym` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/github/apexin-ai/ASI-Bench` | existing_agent_adapters | OpenHands adapter spawns isolated upstream SDK Agent/LocalConversation with tools; adapter family bridges existing external agents. No separate original loop established by inspected adapters. |
| `data/github/harbor-framework/terminal-bench` | task_fixture | Only match is a failing rubric test task; Harbor-native task repository, not a new custom harness. |
| `data/github/harbor-framework/terminal-bench-science` | task_fixture | Only match is a failing rubric test task; Harbor-native task repository, not a new custom harness. |
| `data/github/hilbenchauthors/hil-bench` | benchmark_agent_variant | Narrow review bypassed huge Harbor fixture trees: modified SWE-agent includes SQLEnv and ask_human HTTP client with task instance IDs. Preserve clarification judge service and SQL behavior; upstream fork delta remains to be audited. |
| `data/github/mitdbg/Kramabench` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/github/scaleapi/DrugDiscoveryBench` | existing_agent_configuration | Reviewed scripts/harbor_agents.py: subclasses built-in ClaudeCode, Codex and GeminiCli solely to reuse installed CLI versions; these are installation policies, not new agent loops. |
| `data/github/scaleapi/lhaw` | existing_agents_with_clarification_environment | README, OpenHands main/task and synthetic layout establish pipeline/config wrappers over OpenHands and external SWE-agent; task.py enables simulated-user MCP. Distinct Python Atlas variant is cataloged from mcp-atlas-lhaw acquisition separately. |
| `data/github/scaleapi/mcp-atlas` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/github/scaleapi/mcp-atlas-lhaw` | distinct_reference_agent_version | Python LiteLLM run_mcp_eval loop with MCP tool discovery and usage accumulation; optional ask_user simulator. Different runtime from the TypeScript Atlas harness; preserve separate identity and revision. |
| `data/github/surge-ai/handbook` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/github/xlang-ai/OSWorld-V2` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |
| `data/github/zli12321/LHTB` | harbor_lifecycle_variant | Bundled Harbor materially changes continuation: binary verifier rejection restarts agent until pass/timeout, with process freeze and verifier artifact isolation. Do not classify the entire fork as an unmodified Harbor duplicate. Upstream source SHA is missing; ancestor datasets Git HEAD is not this repo's revision. |
| `data/mercor/APEX-SWE` | task_collection_related_source | Targeted root/README inspection identifies 50 Integration/Observability tasks and explicitly links separately acquired github/Mercor-Intelligence/apex-swe evaluation harness. Original scan bound remains in raw record; task subject repos are not harness candidates. |
| `data/zai-org/terminal-bench-2-verified` | task_fixture | Matches are task-provided baselines, not a benchmark-wide evaluated LLM loop. |
| `arco` | cataloged | Reviewed concrete source entrypoints; runtime validation remains pending. |

## Source roots without an agent filename match

These entries received targeted entrypoint/layout review; classifications describe the inspected source, not an absence claim about all upstream code. Exact inspected files and fingerprints are in the ledger.

| Acquisition root | Semantic disposition | Evidence / finding |
| --- | --- | --- |
| `data/ByteDance-Seed/SCFbench` | scientific_model_evaluator | README and evaluate_scf_gpu.py implement density-functional SCF evaluation and neural-density models, not an evaluated LLM tool loop. |
| `data/OpenMOSS-Team/ABC-Bench` | dataset_packaging | The inspected script builds Hugging Face rows from task.yaml; README links separate OpenMOSS/ABC-Bench code, which is not present in this acquisition root. |
| `data/cais/rli-example-deliverables` | task_deliverables | README and root layout identify human/AI output deliverables; nested application sources are task outputs, not the evaluating harness. |
| `data/cais/rli-public-set` | task_fixtures | README and root layout identify project inputs and human deliverables; nested game/web code belongs to tasks. |
| `data/databricks/officeqa` | dataset_preprocessing | Scanned source transforms parsed documents to Markdown for consumption; no agent decision loop in inspected entrypoint. |
| `data/databricks/officeqa-pro-v2` | dataset_preprocessing | Source renders document bounding boxes; no agent decision loop in inspected entrypoint. |
| `data/facebook/AbstentionBench` | dataset_loader | AbstentionBench.py is a datasets.DatasetBuilder; README links a separate evaluation repo not present here. |
| `data/github/CritPt-Benchmark/CritPt` | custom_solver_composition | cortex_solver composes main/subproblem solves, golden-context or sequential history, optional parsing generation, cached completions and artifacts through Inspect. A distinct benchmark solver composition, not a generic autonomous loop. |
| `data/github/Future-House/ether0` | model_training_and_inference | chat.py formats SFT/RL conversations and reward functions; inspected source defines chemistry model training/inference helpers, not a tool-executing agent loop. |
| `data/github/SalesforceAIResearch/Hard2Verify` | model_evaluation | run_eval/model.py select provider adapters and batch math-verification inference. No environment action loop in inspected evaluation entrypoints. |
| `data/github/allenai/discoverybench` | answer_evaluator | discovery_eval.py receives gold and predicted hypotheses/workflows and calls semantic evaluation; evaluated solver not implemented at this entrypoint. |
| `data/github/amazon-science/SOP-Bench` | output_parser | Inspected parser extracts decisions and compares outputs, not an evaluated agent. Local acquisition contains parser and logging support only in the scanned source layout. |
| `data/github/ast-fri/EnterpriseBench` | original_agent_loop | build_react_agent_graph defines think/action/observe/clarify/final nodes, parsing and input correction; client.py wraps local benchmark tools. Distinct LangGraph ReAct runtime. |
| `data/github/databricks/officeqa` | answer_evaluator_and_preprocessing | reward.py scores normalized numeric/text answers; corpus scripts preprocess documents. README-reported agent results do not imply a released local agent loop. |
| `data/github/facebookresearch/abstentionbench-materialized` | local_acquisition_helper | materialize_recipe.py materializes datasets from the neighboring Hugging Face mirror, not original agent source; source provenance remains absent. |
| `data/github/facebookresearch/airs-bench` | submission_evaluator | testing_util.py executes submitted code under timeout and compares results; it does not make model decisions. |
| `data/github/microsoft/livedrbench` | answer_evaluator | LiveDRBenchEval loads submitted claims and computes grading metrics; the evaluated research agent is external. |
| `data/github/scaleapi/aspi` | benchmark_pipeline_variant | AgentDojo pipeline with task/user clarification phases, injected follow-up turns, replayed environments and optional defenses. LiteLLM element is a provider adapter; the material candidate is the benchmark orchestration, not that element alone. |
| `data/github/scaleapi/scipredict` | single_request_evaluation | main_qa.py uses a prompt template per row with response validation and provider client; no environment tool loop at the inspected entrypoint. |
| `data/github/serein356/ConflictGuard` | model_intervention_evaluator | Adapter-driven single-sample GUI-action evaluation with activation steering of local models; no interactive desktop execution loop established. |
| `data/github/surge-ai/chartography` | existing_solver_configuration | Inspect Task with built-in generate and benchmark scorer; provider family registration is compatibility configuration. |
| `data/github/surge-ai/complex-constraints` | existing_solver_configuration | Single-turn Inspect generate plus criterion grading, not a new agent loop. |
| `data/github/surge-ai/gdp-pdf` | existing_solver_configuration | Inspect generate with PDF transport override and rubric scorer; no new decision loop. |
| `data/github/ucsb-mlsec/DevOps-Gym` | dataset_construction_and_environment | README and collect/build_dataset.py describe task collection and container tooling. Scanned source layout does not establish a released evaluated agent loop. |
| `data/github/zapier/AutomationBench` | existing_framework_environment | AutomationBenchEnv subclasses verifiers.StatefulToolEnv, registers tools and task-specific restrictions/world state; the model loop belongs to verifiers. |
| `data/harborframework/harbor-mix` | harbor_task_collection | README and task layout identify 100 flattened Harbor tasks, reference solutions and verifiers; source belongs to task assets. |
| `data/laude-institute/sandboxes-tasks` | harbor_task_collection | Root layout inspected: task instruction/environment/solution directories and Apache-2.0 dataset declaration, not an acquisition of an agent runtime. |
| `data/openai/gdpval` | task_deliverables | README and deliverable_files layout identify task reference files and deliverables, not evaluated agent runtime. |
| `data/openai/genebench-pro-public-package` | reference_grader | reference_grader.py computes numeric/composite submission scores; no evaluated agent. |
| `data/osunlp/Mind2Web-2` | task_evaluation_scripts | README and evaluation_scripts layout identify dynamic task verifiers; Agent-as-a-Judge is evaluator methodology, not evidence of a released evaluated search loop in this root. |
| `data/snorkelai/finqa-env` | environment_adapter | MCPToolClient and MCPEnvironment subclasses expose/reset financial tools and grade answer actions; no model inference loop. |
| `data/snorkelai/finqa-reasoning-env` | existing_framework_environment | load_environment returns verifiers.ToolEnv with prompt, tools and rubric. Acquisition revision/source metadata remain unresolved. |
| `data/xlangai/CUA-Gym` | task_artifact_materialization | README describes task metadata/artifact archives; materialize_dataset_urls.py replaces endpoint placeholders in task assets. |
| `data/yatin-superintelligence/blood-pathology-lims-environment` | original_agent_loop | inference.py maintains messages, parses JSON commands, steps OpenEnv, records rewards, and stops at done/20 steps. README declares CC-BY-4.0 for the dataset; code reuse terms need confirmation. |
| `data/yatin-superintelligence/digital-hospital-environment` | original_agent_loop | inference.py drives role episodes through HTTP, preserves rolling context/phase summaries, parses actions and stops on environment completion. README license statement expressly covers dataset, so code reuse terms remain unresolved. |

## Provenance reconciliation

Atlas and Atlas-LHAW share an upstream remote but have different local source histories and runtime shapes. The main Atlas harness is TypeScript; the LHAW acquisition exposes a Python LiteLLM/MCP loop with optional simulated-user clarification. They now have separate identities rather than an assumed shared implementation.

Atlas acquisition metadata lacked a SHA. All 20 tracked blobs under `services/agent-harness/` and `LICENSE` matched the immutable GitHub tree at `f24ba3fb0bfa484c86acb28431fad6d7282455f9`. All 12 EnterpriseOps blobs under `orchestrators/`, `benchmark/`, `pyproject.toml` and `LICENSE` matched `271f2c357f763376997dfd16807fcde2474ae41b`. Both tree responses were untruncated. These comparisons establish reviewed component pins, not whole-archive equality.

ARCO's Git checkout was clean at the reviewed revision. Archive metadata records known modifications where available, including KramaBench's legal-data path adjustment. Inspected-file SHA256 fingerprints preserve local bytes; an acquisition SHA alone does not establish an unmodified archive.

LHTB has material continuation and verifier-isolation changes to bundled Harbor, but its acquisition metadata lacks a revision. Git commands there resolve the ancestor datasets repository, not LHTB itself. Its catalog record intentionally has an empty revision and a packaging blocker.

## Refresh and remaining review

Run [the read-only inventory script](../../scripts/agents/inventory.py), then reconcile its raw JSON with this maintained ledger. It performs no network fetches or source writes. Preserve semantic dispositions, inspected-file evidence and upstream comparisons when refreshing.

Complete component-to-upstream comparisons and inherited scaffold/license reviews before packaging the additional entries. External repositories linked only from dataset READMEs (including ABC-Bench, AbstentionBench and EnigmaEval's simple-evals) are follow-up acquisitions, not silently reviewed sources. Pruned task archives, source below scanner limits, and material changes after inspected fingerprints remain outside this targeted review.

Use [discoveries.md](discoveries.md) for the eleven new candidates and [the integration runbook](integration.md) for admission requirements. None of the new discovery entries claims a working Harbor adapter.
