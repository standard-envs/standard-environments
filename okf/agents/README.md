---
type: index
title: "Agents and harnesses"
description: "Maintained provenance and implementation-status index for benchmark-native agent policies."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "packages/ge-core/src/ge_core/agent_catalog.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/PORTS.md"
covers:
  - "packages/ge-core/src/ge_core/benchmark_agents/**"
  - "packages/ge-core/src/ge_core/harbor/custom_agents.py"
  - "packages/ge-core/src/ge_core/harbor/source_identity.py"
  - "services/api/src/ge_api/services/agent_catalog.py"
generated:
  by: "process:harbor-direct-catalog-reconstruction"
  at: "2026-09-10T00:00:00Z"
stale_after: "2026-12-09T00:00:00Z"
related:
  - "okf/agents/qualification-2026-09-10.md"
  - "okf/README.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/agent-roster.md"
depends_on: []
implements: []
supersedes: []
---

# Agents and harnesses

The [catalog](catalog.json) records 26 benchmark-authored source identities.
Discovery is provenance, not permission to run an agent. Twelve policies have
reviewed direct Harbor implementations registered alongside built-in harnesses.
The existing source-bound gateway smoke ledger controls route availability;
catalog status does not. Harbor remains the
sole owner of environments, trials, cancellation, grading and results.

The package [catalog loader](../../packages/ge-core/src/ge_core/agent_catalog.py)
validates this data from an installed wheel or a canonical checkout. The
[direct-port notes](../../packages/ge-core/src/ge_core/benchmark_agents/PORTS.md)
document source-derived behavior, deliberate Harbor adaptations and the limits
of fixture evidence.

## Reviewed direct policies

| Family | Policy IDs |
| --- | --- |
| Archipelago | `archipelago-loop`, `archipelago-loop-truncated-tools`, `archipelago-react-toolbelt`, `archipelago-singleshot`, `archipelago-responses` |
| MCP Atlas | `mcp-atlas-reference`, `mcp-atlas-lhaw-python` |
| EnterpriseOps | `enterpriseops-react`, `enterpriseops-planner-react`, `enterpriseops-decomposing-planner` |
| APEX-SWE | `apex-swe-integration` |
| EnterpriseBench | `enterprisebench-react` |

All twelve completed real-model Harbor trials on 2026-09-10; eight passed their
chosen task and four completed execution but failed grading. See the
[qualification record](qualification-2026-09-10.md), including unsuccessful runs.
They remain `adapting` until GUI select-to-results acceptance is complete.

`GET /agents` includes built-ins and imported policies; the GUI fetches every
page. `GET /agents/catalog` retains distinct provenance without duplicate IDs.
Select a task matching each policy's requirements: most MCP policies require
task-provided stdio servers; Singleshot and Responses do not execute task tools.

For operator smoke runs, `ge registry smoke-gateway --agent-config config.json`
accepts non-secret Harbor agent kwargs. One-request policies can set
`final_answer_path` for file-graded tasks. This option uploads the exact model
answer; it does not extract an integer or otherwise repair an incorrect answer.
The GUI does not yet expose these custom kwargs.

## Research candidates

The remaining source identities are research candidates: `handbook-openhands`,
`fm-bench-llm`, `ale-claw`, `osworld-reference`, `kramabench-dsguru`,
`kramabench-smolagents`, `kc-bench-llm`, `swe-gate-scaffolds`,
`hil-bench-swe-agent`, `lhtb-continuation`, `critpt-cortex-solver`,
`aspi-agentdojo-pipeline`, `pathology-json-agent` and
`digital-hospital-role-agent`. Handbook has no direct Harbor port; its SDK and
dependency direction remains a separate decision, so the catalog does not
recommend installing or invoking its runner.

Admission and model-route authority come from the current
[Harbor harness matrix](../architectures/harbor-harness-matrix.md) and
[agent-roster contract](../schemas/agent-roster.md), not from catalog status.
