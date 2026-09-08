---
type: research
title: "Benchmark-native harness implementation checkpoint"
description: "Implemented catalog and adapters, reproducible verification, and remaining integration gates."
status: draft
tags: [agents, harbor, validation]
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "packages/ge-core/src/ge_core/harbor/custom_agents.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/README.md"
  - resource: "packages/ge-core/tests/test_agent_catalog.py"
  - resource: "services/api/tests/test_agent_catalog_api.py"
generated:
  by: "process:benchmark-native-harness-implementation"
  at: "2026-09-08T18:58:41Z"
stale_after: "2026-12-08T18:58:41Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/integration.md"
  - "okf/agents/survey.md"
depends_on: []
implements: []
supersedes: []
---

# Benchmark-native harness implementation checkpoint

This is a local implementation checkpoint, not completion of live benchmark
validation or a deployment approval. Work is isolated on
`feat/benchmark-native-harnesses`, based on `4c470ab9`.

## Implemented

- Maintained catalog: 26 benchmark-native entries; survey of 216 acquisition
  roots with bounded scans and 52 targeted semantic follow-ups. This is not a
  claim that every contributed upstream agent has been exhaustively reviewed.
- Site: `/agents` combines those records with the installed Harbor factory,
  with search, filters, source/license details and explicit compatibility status.
- API: separate discovery endpoint and caller-specific paginated launch roster.
  The web selector consumes all pages; the ten new bindings take the pinned
  41-agent native roster beyond its default 50-item page.
- Ten Harbor bindings: Archipelago's five variants, Handbook OpenHands,
  MCP Atlas Reference and EnterpriseOps's three orchestrators. Isolated runtime
  recipes retain immutable upstream sources/dependency inputs. Task services
  and databases remain environment-owned; credentials are explicitly scoped.
- FM-Bench, ALE Claw and OSWorld have tested native execution seams plus
  environment-contract documents, **not** complete Harbor adapters.
- Source catalog data and all runtime helpers/recipes are included in the
  built ge-core wheel; deployed code does not consult the research HDD.

All ten custom bindings remain unavailable through API submission. Editing
catalog status cannot bypass their retained-proof admission guard.

## Verification on 2026-09-08

| Check | Result | Limit |
| --- | --- | --- |
| Adapter, catalog and Harbor-boundary suite | 69 passed, 1 skipped | Optional OSWorld isolated-runtime probe skipped in the parent rerun |
| Existing local runner, Harbor runtime/pin, GCP script and inventory tests | 178 passed; 3 subtests passed | Non-live regression tests |
| API catalog and caller-specific roster | 60 passed | Private test Postgres, fixture credentials |
| Existing job API suite | 114 passed | Repeated after all ten unavailable bindings were present |
| Catalog, selector, navigation and client web tests | 117 passed | Component/client tests, not visual browser QA |
| Python typing | 297 source files passed | Full configured source set |
| Python formatting/lint; web typing/lint | Passed | No assertions relaxed |
| Production web build | Passed with webpack | Turbopack rejects this worktree's external node_modules symlink |
| OpenAPI contract check | Passed | Generated schema is current |
| Strict GE-graph OKF validation | Passed | Uses CI's external `.notes` companion-root setting |
| OKF freshness comparison and impact | No introduced freshness findings; impact passed | Existing freshness warnings remain visible |
| ge-core wheel and installer shell syntax | Passed | No benchmark image or live route certification |

Actual pinned upstream executables—not substitute loops—were exercised for
all five Archipelago variants, all three EnterpriseOps orchestrators, Atlas
and FM-Bench. Model/MCP/game transport fixtures are deterministic. Coverage
includes multiple tool calls, failed tools, truncation, actual ReSum compaction,
loop limits, planner/subtask memory, process cancellation and committed work at
a spend cap. This is integration feasibility evidence, not live model evidence.

OSWorld's implementation lane separately ran its actual `pyautogui` prediction
fixture in a temporary interpreter. That dependency resolution was exploratory,
not a retained frozen runtime. ALE lifecycle tests use a fake deployer.
No interactive browser was available; the local page and API returned HTTP 200.

Reproduce tests from the repository root with the normal project environment.
The package's [runtime README](../../packages/ge-core/src/ge_core/benchmark_agents/README.md)
and each `*_README.md` describe optional native-probe environment variables.
Native probes require separate pinned upstream runtimes; never install those
conflicting dependencies into the GE worker environment.

## Remaining gates

1. Select the approved model-route configuration and benchmark sandbox/task
   pairing. Record image/task digests, adapter/upstream revisions and model
   route, run actual Harbor trials, inspect graders and retained artifacts.
   No paid model route or benchmark sandbox was assumed in this implementation.
2. Implement the task-owned game/desktop lifecycle contracts documented beside
   the FM-Bench, ALE and OSWorld seams, including packaging, cancellation,
   snapshot ownership, artifact conversion and real grader execution.
3. Resolve Atlas's pinned npm audit findings (13 total, including 8 high) before
   promotion; do not silently upgrade its source or lockfile.
4. Resolve missing OSWorld gated task/assets and the pinned `computer_13`
   constructor's unescaped-prompt-brace failure. Its working `pyautogui` fixture
   does not prove desktop integration. ALE-v1.0 is not Harbor ATIF.
5. Resolve the catalog's remaining license/provenance blockers before copying
   source or adding runtime bindings. Additional discoveries are research
   candidates, not implied implementations.

## Review notes

The simplification pass consolidated duplicate remote process cancellation.
Broader transport consolidation, caching, log streaming and API-field removal
were not applied: they need explicit behavior/performance evidence or would
change the public contract. Typing and pagination-test defects found by the
checks were corrected without relaxing assertions. Upstream vendored code was
left byte-identical. No external code-review job, push, PR or deployment ran;
the repository retires unsolicited independent per-diff review.
