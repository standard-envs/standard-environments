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
  - resource: "okf/research/gateway-smokes.json"
  - resource: "packages/ge-core/src/ge_core/agent_catalog.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/PORTS.md"
covers:
  - "packages/ge-core/src/ge_core/benchmark_agents/**"
  - "packages/ge-core/src/ge_core/harbor/custom_agents.py"
  - "packages/ge-core/src/ge_core/harbor/custom_agent_loader.py"
  - "packages/ge-core/src/ge_core/harbor/source_identity.py"
generated:
  by: "process:harbor-direct-catalog-reconstruction"
  at: "2026-09-29T19:13:00Z"
stale_after: "2027-01-01T00:00:00Z"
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
Discovery alone is provenance, not permission to run an agent. Twelve policies
have reviewed direct Harbor implementations and are registered in Harbor's
runtime roster with source-bound OpenRouter admission. Harbor remains the sole
owner of environments, trials, cancellation, grading and results.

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

The MCP Atlas LHAW Python reviewed revision retains `services/mcp_eval/mcp_completion/agent_eval.py` and `services/mcp_eval/mcp_completion/user_tool.py`; those paths are absent at the observed upstream HEAD.

The Archipelago port base remains `5782671c5bfefb154fd13210b21705feb29e38f0`, while its catalog browsing reference is `888cfeef61d2b2244e9db2abd33d4241aa155c85`.

All twelve completed real-model Harbor trials on 2026-09-10; eight passed their
chosen task and four completed execution but failed grading. See the
[qualification record](qualification-2026-09-10.md), including unsuccessful runs.
They remain `adapting` until GUI select-to-results acceptance is complete.

The registry exposes all twelve through `GET /agents` and `/agents/catalog`.
Its runner bindings resolve only maintained import paths, and the runner image
contract covers each policy's complete declared source closure. Fourteen
retained real-run records prove the policies on the OpenRouter gateway; each
names the source hash it ran on, and a proof holds after later source edits
because it is matched on harness and protocol, not on that hash. The GUI does not yet provide select-to-results acceptance.
Since 2026-09-29 the committed ledger (`okf/research/gateway-smokes.json`) also holds
the 17 self-hosted smokes from the ticket-415 Qwen sweep, and the control-plane image
ships it, so production's roster reads the same proofs as a checkout.
Operators must select a task matching each policy's requirements: most MCP
policies require task-provided stdio servers; Singleshot and Responses do not
execute task tools.
Singleshot records the provider that served a streamed OpenRouter reply when
OpenRouter names one. [Serving provider](../architectures/platform-gateway.md#serving-provider-2026-11-07)

Two policies send a built-in temperature of 0.1 from their source:
`enterprisebench-react` and `apex-swe-integration`. Since 2026-10-04 their
registry rows declare `run_sampling_fields`, so a run on a self-hosted model
with sampling set hands them its temperature and top-p as
`sampling_temperature` and `sampling_top_p`, which replace the built-in and any
configured value (`with_run_sampling`). The MCP Atlas LHAW port picks its provider
client from the model's name; a self-hosted model, under its `self-hosted/` name or the
alias an older job carries, is never read as Anthropic or Gemini whatever its id
contains (`_is_self_hosted_model` in `atlas_lhaw.py`). APEX-SWE still forces temperature 1 for
the models its policy lists. The other ten send no sampling of their own and
use the gateway deployment's values.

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
