---
type: index
title: "Agents and harnesses"
description: "Maintained provenance and compatibility catalog for benchmark-native agents alongside Harbor's built-in harnesses."
tags:
  - agents
  - harbor
  - benchmark-native
status: draft
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "scripts/agents/inventory.py"
  - resource: "scripts/agents/README.md"
  - resource: "docs/superpowers/specs/2026-09-09-benchmark-native-gui-onboarding-design.md"
  - resource: "docs/superpowers/plans/2026-09-09-native-launch-contracts.md"
  - resource: "docs/superpowers/plans/2026-09-09-native-gateway-integration.md"
  - resource: "docs/superpowers/plans/2026-09-09-native-task-admission.md"
generated:
  by: "process:benchmark-native-harness-survey"
  at: "2026-09-09T19:24:13Z"
stale_after: "2026-12-09T19:24:13Z"
related:
  - "okf/README.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/agent-roster.md"
  - "okf/agents/integration.md"
  - "okf/agents/survey.md"
  - "okf/agents/discoveries.md"
  - "okf/agents/implementation-status.md"
  - "okf/agents/archipelago.md"
  - "okf/agents/handbook.md"
  - "okf/agents/mcp-atlas.md"
  - "okf/agents/enterpriseops.md"
  - "okf/agents/fm-bench.md"
  - "okf/agents/agents-last-exam.md"
  - "okf/agents/osworld.md"
  - "okf/agents/kramabench.md"
depends_on: []
implements: []
supersedes: []
covers:
  - "okf/agents/catalog.json"
  - "scripts/agents/**"
  - "packages/ge-core/src/ge_core/agent_catalog.py"
  - "services/api/src/ge_api/services/agent_catalog.py"
  - "web/src/app/(app)/agents/**"
  - "web/src/data/agent-catalog-*.ts"
---

# Agents and harnesses

This section records agents supplied by benchmark authors and the work required to run them through Harbor. [The catalog](catalog.json) is the maintained machine-readable source for the site's benchmark-native records. Harbor's installed factory remains the authority for built-in identifiers; those records are discovered at runtime rather than copied here.

Start with the [source survey](survey.md) for coverage and unresolved candidates, and [additional discoveries](discoveries.md) for the semantic follow-up. The catalog contains 26 benchmark-native entries, not 26 launchable adapters. Follow the [integration runbook](integration.md) when adapting a source implementation, changing a runtime pin or promoting its status.

| Wave | Family | Intended behavior |
| --- | --- | --- |
| 1 | [Archipelago](archipelago.md) | Five separately identified implementations, including single-request variants |
| 1 | [Handbook](handbook.md) | Existing benchmark-specific Harbor OpenHands agent |
| 2 | [MCP Atlas](mcp-atlas.md) | TypeScript MCP loop and sandbox API |
| 2 | [EnterpriseOps](enterpriseops.md) | ReAct, planner-ReAct and decomposing planner |
| 3 | [FM-Bench](fm-bench.md) | Game decision stops, memory and spend limits |
| 4 | [ALE Claw](agents-last-exam.md) | Desktop actions, compaction and memory |
| 4 | [OSWorld](osworld.md) | Desktop observations and actions |
| Blocked | [KramaBench](kramabench.md) | DS-Guru and benchmark-specific Smolagents variants; unresolved code reuse terms |

## Status and authority

`discovered` means source has been identified; `adapting` means integration work has begun; `blocked` means a concrete prerequisite is unresolved; `validated` requires retained representative runtime evidence. A source inspection, passing unit tests or successful import is insufficient to mark an agent validated.

Catalog status is distinct from launch availability. The approved server-side adapter registry, supported task pairing, runtime prerequisites and caller's model credentials determine admission. Sampled Archipelago trial evidence is retained, but no new binding has completed all admission gates. Family pages distinguish measured integration behavior from broader validation and deployment claims.

Ten identities have Harbor adapter bindings: five Archipelago variants, Handbook OpenHands, MCP Atlas Reference and three EnterpriseOps orchestrators. All remain unavailable through API submission. FM-Bench, ALE Claw and OSWorld have narrower tested execution seams and documented environment contracts, not launchable Harbor adapters. The remaining entries are research or blocked candidates.

See the [implementation checkpoint](implementation-status.md) for verification results and remaining gates.

The catalog and every launch-roster page use the site's authenticated same-origin
API bridge. Browser requests do not supply development identity headers.

The [local validation tools](../../scripts/agents/README.md) include a
checksummed, non-overwriting preparation command and image recipe for the sampled
APEX prose contract. They preserve the shared dataset and historical trials;
preparing a task does not promote its agent or claim a passing benchmark score.

The next usability milestone is described in the
[GUI onboarding design](../../docs/superpowers/specs/2026-09-09-benchmark-native-gui-onboarding-design.md):
make each of the ten implemented variants launchable on a verified task/model
pairing, then expand through additional dataset-native candidates. The design
was approved on 2026-09-09. The first
[implementation plan](../../docs/superpowers/plans/2026-09-09-native-launch-contracts.md)
establishes the exact-pairing launch contract; it does not change current
admission or claim that the GUI launch path is finished.
The following [gateway integration](../../docs/superpowers/plans/2026-09-09-native-gateway-integration.md)
projects source-bound native routing through the existing registry while keeping
all custom API launch blocks in place.
The [task-admission work](../../docs/superpowers/plans/2026-09-09-native-task-admission.md)
adds shared task-image inspection and frozen-profile checks. Worker enforcement,
API submission and single-job agent retry admission are connected. Task-aware GUI
selection, group replacements, grader-only retries and live qualification remain
in progress; no qualifying deployment profile has been installed.
