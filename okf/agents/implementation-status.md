---
type: research
title: "Benchmark-native harness implementation checkpoint"
description: "Implemented catalog and adapters, reproducible verification, and remaining integration gates."
status: draft
tags: [agents, harbor, validation]
sources:
  - resource: "okf/agents/catalog.json"
  - resource: "packages/ge-core/src/ge_core/harbor/custom_agents.py"
  - resource: "packages/ge-core/src/ge_core/harbor/native_launch.py"
  - resource: "packages/ge-core/tests/test_native_launch.py"
  - resource: "packages/ge-core/tests/test_native_gateway.py"
  - resource: "packages/ge-core/tests/test_native_admission.py"
  - resource: "packages/ge-core/tests/test_native_task.py"
  - resource: "services/worker/tests/test_native_worker_launch.py"
  - resource: "services/api/tests/test_native_task_admission.py"
  - resource: "packages/ge-core/src/ge_core/harbor/harness_registry.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/README.md"
  - resource: "packages/ge-core/tests/test_agent_catalog.py"
  - resource: "services/api/tests/test_agent_catalog_api.py"
  - resource: "services/api/src/ge_api/routers/agents.py"
  - resource: "web/src/components/openrouter-model-combobox.tsx"
  - resource: "docs/spike/benchmark-native-free-20260908/summary.json"
  - resource: "docs/spike/benchmark-native-free-20260908/debug-followup.json"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_runner.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_recovery.py"
  - resource: "docs/spike/benchmark-native-free-20260908/recovery-followup.json"
  - resource: "docs/spike/benchmark-native-free-20260908/cheap-followup.json"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/archipelago_delivery.py"
  - resource: "docs/spike/benchmark-native-free-20260908/delivery-followup.json"
  - resource: "docs/spike/benchmark-native-free-20260908/console-followup.json"
  - resource: "docs/spike/benchmark-native-free-20260908/required-prose-answer.patch"
  - resource: "docs/spike/benchmark-native-free-20260908/console-answer-contract.patch"
  - resource: "docs/spike/benchmark-native-free-20260908/probe_prose_guard.py"
  - resource: "scripts/agents/prepare_apex_trial.py"
  - resource: "scripts/agents/test_prepare_apex_trial.py"
  - resource: "scripts/agents/README.md"
  - resource: "scripts/agents/recipes/Dockerfile.apex"
  - resource: "scripts/agents/recipes/apex-mcp.json"
  - resource: "docs/spike/benchmark-native-free-20260908/preparation-followup.json"
  - resource: "docs/spike/benchmark-native-free-20260908/prebuilt-followup.json"
generated:
  by: "process:benchmark-native-harness-implementation"
  at: "2026-09-09T19:24:13Z"
stale_after: "2026-12-09T19:24:13Z"
related:
  - "okf/agents/README.md"
  - "okf/agents/integration.md"
  - "okf/agents/survey.md"
depends_on: []
implements: []
supersedes: []
---

# Benchmark-native harness implementation checkpoint

This is a local implementation and sampled live-trial checkpoint, not complete
benchmark validation or a deployment approval. Work is isolated on
`feat/benchmark-native-harnesses`, synchronized with main `f8081158`.

The sync preserves main's owner checks and AWS execution splitting alongside
native preflight. Catalog and paginated roster requests use the authenticated
same-origin bridge. Fresh checks passed 287 focused Python tests and 111 web
tests, Python/web type checks and lint; one existing Starlette/httpx warning
remains. No new live trial or browser acceptance was performed. The requested
regular PR is a review checkpoint, not approval to merge or enable the ten adapters.

[PR 294](https://github.com/davidbzyk/general-environments/pull/294) is open as a
regular PR, with auto-merge disabled. The publish gate on `22d78d82` passed 6,019
Python tests (45 skipped, 10 warnings) and 1,393 web tests, contracts, lint and
types. A subsequent main-to-feature sync has only timestamp/generated-graph
conflicts; 119 migration/native admission tests pass on the combined tree.
That sync still requires its own pre-push gate; no new live qualification is claimed.

## Implemented

- Maintained catalog: 26 benchmark-native entries; survey of 216 acquisition
  roots with bounded scans and 52 targeted semantic follow-ups. This is not a
  claim that every contributed upstream agent has been exhaustively reviewed.
- Site: `/agents` combines those records with the installed Harbor factory,
  with search, filters, source/license details and explicit compatibility status.
- API: separate discovery endpoint and caller-specific paginated launch roster.
  The web selector consumes all pages, including when custom bindings take the
  installed Harbor roster beyond its default 50-item page.
- Ten Harbor bindings: Archipelago's five variants, Handbook OpenHands,
  MCP Atlas Reference and EnterpriseOps's three orchestrators. Isolated runtime
  recipes retain immutable upstream sources/dependency inputs. Task services
  and databases remain environment-owned; credentials are explicitly scoped.
- FM-Bench, ALE Claw and OSWorld have tested native execution seams plus
  environment-contract documents, **not** complete Harbor adapters.
- Source catalog data and all runtime helpers/recipes are included in the
  built ge-core wheel; deployed code does not consult the research HDD.

All ten custom bindings remain unavailable in the global roster. The API can now
admit exact operator-qualified task/model profiles, but no qualifying registry
has been installed. Editing catalog status cannot bypass retained-proof admission.

## API admission checkpoint, 2026-09-09

Task/draft submission and canonical run-group preflight now use stored task files,
operator profiles and fresh model catalogs before credential probes or child
allocation. Layered task inspection verifies only bounded control blobs, without
materializing worlds. The service freezes admitted profiles into persisted config;
single-job agent retries revalidate the original receipt before credentials.

Observed evidence: **276 focused tests passed**, including 24 native API/storage
tests, the prior core/worker suites and three existing API-to-worker/cancellation
tests. Tests use real isolated PostgreSQL and local CAS, with fixture gateway and
model catalog boundaries. Positive HTTP submission saves the approved native
import, receipt and unactivated route; all/subset groups with one unqualified
task leave no child jobs; private tasks remain hidden; removed retry proof refuses.
Mypy passed for seven changed source files. No benchmark or model trial ran.

The wider job/run-group sweep first reported 226 passed, three import-path
failures and nine fresh-database migration errors. All three import failures
passed with this worktree's worker source explicitly included in `PYTHONPATH`.
The nine isolated concurrency fixtures still hit the unchanged enum migration
transaction boundary at revision 017; the base test database was bootstrapped by
committing revision 012 before continuing to head. This is not an all-suite pass.

API integration also caught and fixed an earlier worker-fixture mismatch:
durable routes store `openai_compatible`, not the source-proof label `openai`.
GUI compatibility/selection, native group replacements and grader-only retries,
execution-time image availability, fresh live pairings and additional harness
onboarding remain open. Reconcile newer main before new live qualification.

## Approved GUI milestone: launch-contract foundation, 2026-09-09

Dave approved the [GUI design](../../docs/superpowers/specs/2026-09-09-benchmark-native-gui-onboarding-design.md).
The first [implementation plan](../../docs/superpowers/plans/2026-09-09-native-launch-contracts.md)
adds a typed exact-pairing resolver and immutable profile/evidence identities.
Bindings now declare the native model API operation and allowed profile kwargs;
Responses cannot inherit Chat Completions evidence. See the
[integration contract](integration.md#trusted-launch-profiles) for trust boundaries.

Test-first evidence: the initial contract was absent, then 18 new rejection cases
failed against the minimal implementation. After validation was implemented,
the focused launch-contract, core catalog and API catalog suites passed **70
tests** (one existing Starlette/httpx deprecation warning). Ruff passed for the
three changed Python files, and mypy passed for both core source files.

This checkpoint includes no new model calls, runtime builds or GUI launches.
Profiles are not yet wired into routing, submission, workers or selectors, so
all ten admission blocks remain. The next work is gateway/credential projection,
task-aware API and worker enforcement, then GUI consumption and real retained
pairings for every variant. Additional feasible dataset-native candidates remain
part of the broader goal.

## Source-bound native routing checkpoint, 2026-09-09

The [gateway integration plan](../../docs/superpowers/plans/2026-09-09-native-gateway-integration.md)
adds custom delivery declarations and current package-source fingerprints to the
existing registry. Its inventory is now 41 Harbor factory entries plus ten custom
bindings; this is distinct from the discovery catalog's 26 custom candidates.
Native retained proof binds operation and model exactly. Source drift invalidates
both cached snapshots and in-memory route planning; missing custom source leaves
Harbor-native routes intact. No custom public admission blocker was removed.

Runtime wrappers now capture source identity before launching. Native result
validation requires that recorded identity and the approved import. This is
declaration/transport infrastructure, not a replacement for actual request,
gateway-usage, task-service, output and verifier artifact audits.

Verification: **174 focused tests passed**, including native gateway/profile,
registry integrity, catalog/API catalog, Archipelago, shared process and Handbook
coverage. New source/proof and pre-execution identity cases were observed failing
before implementation. All repository Ruff checks passed; mypy passed for six
changed source files. The existing Starlette/httpx warning remains. Tests used
local fixtures, not new live model calls or benchmarks. There is still no new GUI
launch evidence, and task-aware submission/worker/GUI integration remains open.

## Shared task-admission and frozen-config checkpoint, 2026-09-09

The [task-admission plan](../../docs/superpowers/plans/2026-09-09-native-task-admission.md)
now has a strict prebuilt-image inspector, operator registry loader and pure
admission/frozen-configuration helpers. Initial selection checks current native
source, task/images/model/lane and gateway proof. Frozen validation keeps the
original profile ID and refuses changed native execution fields or replacement
profiles. Built-in entries remain unchanged.

The image inspector was also run read-only against the prepared APEX v2 task.
It returned the actual agent image `sha256:fe1fecfbbd3bcb6e1cc970689205547bbc54d5d2914f085ef38206911b188c6c`
and verifier image `sha256:7e48e9e309ebce8905c448596c682c2a8f90886068a7410dcccb149dfb2a2bda`.
No task or image was changed and no model request occurred.

Verification: **216 focused tests passed**, covering the prior routing/runtime
checks plus image inspection, registry loading and immutable admission helpers.
New missing interfaces and four malformed-declaration cases failed before their
implementations. Focused mypy passed for three changed source files. This is not
API/worker/GUI integration: those consumers, stored-bundle verification, live
image/model checks and receipt stripping before Harbor remain open. All ten public
native launch blocks remain, and no fixture proof is deployed.

## Worker enforcement checkpoint, 2026-09-09

The durable worker now validates native profiles after bundle materialization
and before credential resolution or gateway activation. It reads deployment-owned
profiles, verifies the actual task-tree digest and image declarations, and checks
the original profile and exact LiteLLM route. Only the execution copy loses the GE
receipt; stored configuration remains available for retry validation. Built-in
jobs return through their existing path without reading native registries.

Verification: **244 focused tests passed**, including 22 worker-native tests and
the prior catalog, gateway, task and adapter suites. The new claim-order regression
first failed because credentials were accessed before native validation, then
passed with the worker connected. A positive worker-method test reads an actual
temporary operator registry; gateway proof remains fixture-only. No database,
model, container or browser run occurred. Mypy passed for the three changed source
modules. API submission, retries, selectors, real qualifying profiles and remote
execution remain open; no native public admission was enabled.

## Reproducible local task preparation, 2026-09-09



The [local validation tooling](../../scripts/agents/README.md) now prepares
the sampled APEX prose-task contract from an explicitly checksummed source.
It copies instead of mutating or hardlinking the source, refuses overwrites,
requires immutable image references, applies the retained console/guard patches
without fuzz, and emits the Harbor agent configuration plus a provenance receipt.
File-output tasks and different MCP/service contracts are rejected; this is not
a general APEX converter or a shared dataset release.

Twelve preparation tests cover successful output, content determinism, checksum and
image drift, unsupported contracts, symlinks, patch mismatch, overwrite refusal,
source isolation, receipt binding, explicit local-verifier builds and build
failure cleanup. The generated task passed all four offline
verifier regression cases, including the historical false-positive archive.

The checked-in image recipe was built from local benchmark base
`sha256:19a4ae5727919f07343e3c427ca54fecca323b7eae9250609b3ae5db08846841`,
with the immutable Archipelago installer and a 10 KiB, explicitly selected build
context. Build limits were 4 GiB and two CPUs. Result:
`sha256:fe1fecfbbd3bcb6e1cc970689205547bbc54d5d2914f085ef38206911b188c6c`.
The image contains software only, not task worlds or credentials.

A network-disabled, 4 GiB/two-CPU probe initialized all six actual native MCP
servers over stdio, discovering 1/2/6/2/2/2 tools respectively. The loopback HTTP
proxy then exposed all 15 namespaced tools. No model requests were made.
The proxy and validator share `recipes/apex-mcp.json`; tool discovery does not
establish benchmark grading or model capability.

The rebuilt image's prepared task digest is
`ca2dcfd4e2ee83e4ff72febb6bbf938664b1d942730e34a50fb9b1882344e981`;
its agent configuration SHA-256 is
`f1ded70e1d6ef2181d7b930e0d1d0e165031d9fd16306ea8b7d1691ae68e1c4c`.
The full source/preparation record is retained under
`.ge-data/benchmark-native-trials-jUtYdS/prepared-handoff-verified/`.
Image IDs here are local evidence, not published registry artifacts.
A [portable receipt](../../docs/spike/benchmark-native-free-20260908/preparation-followup.json)
binds the recipe hashes, image IDs and verification outcomes.

The first prepared live run (`apex-accounting-prepared-ling-free`) completed the
native agent and delivered 7,659 bytes, but failed **before grading**: Compose
BuildKit interpreted the grader's bare local `sha256:…` ID as a Docker Hub image
name. Its historical result remains an exception with no score. The agent made
16 gateway requests at zero reported spend; the separate judge made no requests.
Both scoped keys were revoked. This distinguishes working answer delivery from
a complete end-to-end trial.

Preparation profile v2 now rejects that BuildKit-incompatible input unless
`--build-local-verifier` is explicit. That mode bakes the patched per-task tests
using the bounded local builder, then gives Harbor the resulting immutable
verifier image ID. Registry manifest references remain supported without a
prebuild. Build failure does not publish a partial bundle; source and historical
task directories remain untouched. The v1 receipt above remains historical.

The v2 local build produced verifier image
`sha256:7e48e9e309ebce8905c448596c682c2a8f90886068a7410dcccb149dfb2a2bda`;
all seven `/tests` files were compared byte-for-byte with the prepared source.
The new task digest is
`96cca22327ef860f1cd0530fcf03a078b0dd0773f87c3958eb271f0d9ae443bd`.
Its real Harbor no-op control (`apex-accounting-prebuilt-nop`) returned
`mean_score=0.0`, `reward=0.0` with no exception and no model credentials.
Preparation plus inventory verification now passes 16 tests and 3 subtests;
script typing, full Python lint and formatting also pass.

### Fresh prepared end-to-end controls and model trial

The same v2 task/image pair now has three completed Harbor trials with no
exceptions. The no-op control returned zero without invoking a judge. The
oracle control returned one on both criteria; its collected 338-byte answer
exactly matched the task's reference. These controls exercise the actual
separate verifier, not a mocked grading function.

The fresh `apex-accounting-prebuilt-ling-free` trial completed in 332.82 seconds:
11 accepted native assistant messages, 20 tool calls and two rejected responses
retained by the opt-in regeneration policy. Its 6,717-byte terminal answer
matched the native delivery receipt, ATIF metadata and collected archive by
SHA-256 (`0dbc3e9591754d625028fec116c78f8024de1949cd2751ddae06955d8ef28153`).
No world files changed or disappeared. Harbor returned `mean_score=0.0` and
`reward=0.0`: this is a successful integration trial, **not a benchmark pass**.

The answer recognized the $29,700 holdback but deferred its adjusting entry as
outside scope. The judge also counted two already-posted entries discussed in
the answer against the rubric's “identifies no more than one journal entry”
criterion. That second judgment is a literal rubric interpretation, not evidence
that the agent proposed two new entries. The raw score is retained unchanged;
these few controls do not certify general judge reliability.

The free agent's 13 gateway requests reported zero spend. The separate DeepSeek
V3.2 judge reported $0.00172694 for this trial and $0.00058634 for the oracle
control. These are cleanup-time gateway snapshots, not reconciled billing.
All scoped keys were revoked. The failed v1 run remains an exception with no
score; it was not overwritten by these fresh runs. A
[portable follow-up receipt](../../docs/spike/benchmark-native-free-20260908/prebuilt-followup.json)
records their artifact hashes, usage, controls and preparation identity.

Final focused verification passed 83 adapter/catalog/native-runtime tests and
40 web catalog/client/selector tests. The `/agents` route returned HTTP 200.
Visual browser QA was **skipped**: the integrated browser reported none
available and the approved fallback was not installed. Component tests and
HTTP success are not a visual pass. The owned development server was stopped.

## Local handoff boundary

The local implementation goal is covered by the maintained source survey,
Agents & Harnesses catalog, ten isolated Harbor bindings, tested runtime
boundaries, and sampled Archipelago Loop/Truncated Tools trials across Handbook
and APEX. The preparation command makes the sampled APEX pairing reproducible
without editing shared datasets. Test-first and real Harbor checks caught both
false completion/delivery defects and the local verifier build failure.

This is not a claim that all 26 catalog entries are launchable or all ten
bindings have live pairing proof. All ten retain their API admission blocks.
Native Handbook OpenHands, Atlas and EnterpriseOps live pairings, desktop/game
environment work, Atlas dependency findings, registry publication and scoped
admission remain follow-up gates documented below. Nothing was pushed, deployed,
or globally enabled. Before promotion, rerun the named pairing controls on the
published images and inspect retained traces, usage and verifier artifacts.

## Review of the preparation tooling

The work-execution and test-first workflows supplied the verification gates.
The simplification pass was inline because the repository's required Sonnet
delegation route was unavailable: it reused the approved binding registry,
shared the MCP declaration data, and retained source-copy/checksum safety checks.
No independent code review was requested; the repository's retirement of
unsolicited per-diff reviews takes precedence over the generic shipping workflow.
No dependency, upstream loop, rubric, admission or shared dataset was changed.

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

1. Expand the sampled live trials below into representative retained-proof
   validation for each intended adapter/task pairing. Inspect model completion
   semantics, output delivery, graders, task/image digests and trajectory fidelity
   before changing admission. No other adapter inherits Archipelago's evidence.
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

## Route selection follow-up, 2026-09-08

The user selected the configured LiteLLM gateway with an OpenRouter free model;
Codex OAuth is an additional route for the supported Codex harness, not an API
key to pass to arbitrary native agents. Read-only database inspection found
the existing OpenRouter API-key and OpenAI OAuth-subscription credential rows.
No credential values were logged or copied into this repository.

Reuse the existing model picker's `GET /agents/openrouter/models?free_only=true`
feature. Its `single_provider_catalog` and `rank_and_filter_models` path checks
reported applicable prices, not a model-name suffix. A fresh live query returned
20 free models. `inclusionai/ling-3.0-flash-fin:free` supports tools, appears in
the database, and was used by 93 existing gateway-route records. The configured
LiteLLM gateway passed its readiness check.

A bounded live route smoke then ran the actual pinned Archipelago Singleshot
implementation through the boundary runner against the gateway alias
`openrouter/inclusionai/ling-3.0-flash-fin:free`. The first 128-token attempt
returned reasoning without a final answer. With a 1,024-token cap, the agent
completed with exit 0 and returned exactly `ROUTE_OK`: native accounting reported
17 prompt tokens, 2 completion/final-answer tokens and 151 reasoning tokens.
Those upstream counters are retained as separate categories, not represented
as a reconciled billing total. Only the single free model was allowed on each
five-minute virtual key, requests set zero provider price ceilings, and each
key was revoked in cleanup. No paid fallback was configured.

This smoke used a real model but no benchmark environment, tools or grader.
It establishes route connectivity, not Harbor task compatibility. The inspected
converted Handbook task lacks the upstream adapter's sibling `system_prompt.md`
because conversion folded that prompt into `instruction.md`; native pairing
must restore the correct prompt boundary and install the pinned runner before
attempting a representative trial. All custom bindings remain unavailable.

## Sampled live task follow-up, 2026-09-08

The user requested one or two tasks across a couple of benchmarks. These are
diagnostics of **Archipelago Loop** through Harbor, not claims that the native
Handbook OpenHands or MCP Atlas adapters passed. The model remains the existing
free-catalog selection `openrouter/inclusionai/ling-3.0-flash-fin:free`, routed
through the configured LiteLLM gateway. The shipped installer fetched the exact
Archipelago revision and installed its frozen lock into each derived task image.
The shared dataset roots were not modified.

### Handbook: receiving report and SOP execution

Task: `handbook/logistics-prairie-star-creamery-7b63c60d`. Only the copied task's
Dockerfile base changed to add the native runtime; instructions, initial files,
simulated services and separate deterministic verifier remained unchanged.
This intentionally uses the converted standard-Harbor prompt boundary, not
the upstream OpenHands system/user prompt split.

| Run | Model calls / tool calls | Raw reward | Interpretation |
| --- | --- | --- | --- |
| No-op control | 0 / 0 | 0.0303 | Existing initial-state partial credit; 0/3 rubrics passed |
| Archipelago Loop, 4,096 response-token cap | 6 / 9 | 0.0303 | Read-only work; final provider response had `finish_reason=length` and no answer |
| Archipelago Loop, 8,192 response-token cap | 7 / 14 | 0.3056 | Workbook mutation, simulated email and Slack messages; 0/3 complete rubrics passed |

All three Harbor trials finished without exceptions. The higher-cap agent run
took 129.45 seconds end-to-end and ended with `finish_reason=stop`. Its failure
details require exact SOP wording: the workbook disposition lacked `quarantine`,
the escalation message missed the required prefix/incident-report phrase, and
the email lacked `Director assessment required`. The verifier was not relaxed
and the task was not edited to improve the score. Partial credit is not a pass.

The lower-cap native loop classified its empty length-limited response as
`completed` and finalized `No content`. The adapter faithfully retained that
upstream status and all tool observations; **native completed is not evidence
of task completion**. Treat response exhaustion as a promotion concern, not
an environment failure or a passing capability result.

Each live trial used an expiring virtual key restricted to the chosen free
alias. Agent requests additionally set zero provider price ceilings; no paid
fallback was configured. Keys were revoked after their trials. Model-native
usage counters remain separate from any gateway billing reconciliation.

### APEX-Accounting: settled-case journal entry

Task: `apex-accounting/world-9-task-4`. Its copied manifest selects a derived
image and healthcheck that starts a FastMCP 3.2.0 stdio-to-HTTP proxy over the
same six task-declared `apex-mcp` servers. That version is already pinned in
Archipelago's frozen runtime. The adapter receives the explicit proxy URL;
the original instructions, world and grader are unchanged. This is a local
transport experiment, not a published new dataset or a general gateway adapter.

Archipelago Loop made 17 tool calls and received seven successful model
responses. A later tool invocation omitted its required `request` argument.
The following model request received repeated OpenRouter/Novita HTTP 400
`invalid_request_error` responses, exhausting the upstream five-attempt retry
loop. The provider response did not establish the precise rejection cause;
do not label it a confirmed context overflow. Harbor retained `RuntimeError`,
native status `error`, all 17 tool calls and no verifier score. Total elapsed
time was 479.07 seconds, including MCP startup and failed-call retries.

The separate grader was configured for the same free alias through LiteLLM,
with other task-declared credentials explicitly blank, but was **not reached**.
Its model routing and grading therefore remain unverified. Even if a future
same-model judge succeeds, that is a diagnostic score, not independent grading
evidence. The small launch script initially masked its final console summary
with an attribute-name error; its cleanup still revoked the key and Harbor's
persisted failure record was unaffected. The retained driver corrects that typo.

### Retained evidence and scope

[Machine-readable results](../../docs/spike/benchmark-native-free-20260908/summary.json)
record task checksums, model/upstream identity, timings, raw rewards, native
usage categories, finish reasons, tool counts and SHA-256 artifact checksums.
Full sanitized trials, copied tasks, image recipes, bridge and launch driver
are retained locally under this worktree's ignored
`.ge-data/benchmark-native-trials-jUtYdS/`, not just in temporary storage.
The private per-process staging directories are excluded; native JSON/logs,
ATIF, final answers, grader logs and collected artifacts are retained.
Use a fresh trial name/directory when reproducing a retained driver run.

Derived image IDs:

- Handbook: `sha256:4aaecf6d5e4071c907577cf1294705aa80f78cfe3daab181e8a2cad7b807a11f`
- APEX-Accounting: `sha256:47b711970afb21cb565e2bf5c38f2813fe50a8d60946ee7a69507b8fbbf32f08`

These trials use fresh disposable task services, not shared benchmark state.
Trial containers were removed and all three live-trial virtual keys revoked.
Images and sanitized evidence remain available for debugging. No API admission
guard, source benchmark, upstream agent loop or rubric was changed.

## Debugging follow-up: empty terminal replies and malformed history

The provider-history failure is now isolated with a minimal live reproduction.
Two requests used the same free alias, prompt, tool schema, tool error and
generation settings. With malformed JSON in the preceding assistant tool-call
arguments the route returned HTTP 400 / Novita `invalid_request_error`; changing
only those arguments to syntactically valid JSON returned HTTP 200 with
`finish_reason=stop`. No tool or model-proposed command was executed by this
probe. The retained APEX trajectory has exactly this defect: its last assistant
tool call contains invalid JSON, while all sixteen preceding calls contain
JSON objects. This supports malformed history as the rejection mechanism,
not the earlier context-overflow hypothesis.

At this checkpoint no automatic argument repair or history rewriting was
introduced. Malformed-call recovery was still unresolved; silently repairing an
attempted shell command would change the benchmark agent's behavior. The
reproduction and sanitized response evidence are retained in the worktree's
`.ge-data/benchmark-native-request-debug-ujw2Ss/`. Its temporary key was revoked.

The empty-response issue has a narrow Harbor-boundary fix. Loop and Truncated
Tools native `status=completed` remains verbatim, but an empty/whitespace-only
terminal assistant message without tool calls adds `runtime_status=incomplete`.
The standalone runner exits nonzero, and Harbor raises after retaining native
artifacts, ATIF, usage and both statuses in agent metadata. A literal nonempty
answer of `No content` is not mistaken for the upstream placeholder. This does
not detect every nonempty truncated response, patch upstream, or resume a loop.

Regression evidence: seven new assertions failed before the change; the two
literal-answer controls passed. After the fix, 33 focused adapter, actual
native-loop, process and catalog tests passed. Ruff formatting/lint and mypy
on both changed source files passed. The isolated native probes exercise the
unchanged pinned implementations; only model/MCP transports are fixtures.

An actual **Handbook rerun with the original 4,096-token cap** confirmed the
fix: four model responses, eleven tool calls, then `finish_reason=length` with
empty terminal content. In 48.58 seconds Harbor retained the native completed
status but reported `runtime_status=incomplete` and `RuntimeError`, with **no
score**. Its task checksum matches both earlier Handbook runs. No benchmark
pass is implied. The trial key was revoked and its container removed.

[Follow-up evidence](../../docs/spike/benchmark-native-free-20260908/debug-followup.json)
retains the live result, artifact hashes and minimal provider comparison.
The earlier four-trial evidence remains unchanged. All admission guards remain
in place; this fixes false completion acceptance, not task capability or APEX
recovery.

## Explicit recovery and additional harness validation

`tool_call_recovery=true` now enables the opt-in GE policy
`regenerate-invalid-tool-calls-v1` for Loop and Truncated Tools Chat Completions.
This is a recorded compatibility mode, not a claim of unmodified upstream
behavior. The default remains unchanged and upstream files are not patched.
Any response containing non-object or invalid JSON tool arguments is withheld
in full, including valid sibling calls. The model receives the rejected message
as plain text and feedback; two regeneration attempts are permitted per native
generation call. No proposed command is repaired or executed from the rejected
response. Exhaustion retains upstream's `failed` status. Transport errors and
cancellation propagate without an extra wrapper retry.

Native JSON retains rejected messages/raw usage; metadata and ATIF extras
identify the policy and discarded counters. Harbor usage includes known
discarded-response counters without altering upstream usage. Cost is unknown
when rejected responses make the native cost incomplete. Recovery rejects
native token/cost budgets and non-default accounting modes; use gateway spend
limits and the outer runtime limit. Native step limits are not total request
limits once regeneration is enabled.

The first recovery-enabled APEX rerun rejected one two-call response, regenerated
valid calls and continued through fifteen native model responses. Neither
rejected call ID has an executed tool observation. It stopped at the configured
15-step limit after 301.63 seconds, with no final delivery or score. Rejected
usage (26,422 prompt, 345 completion, 25,088 cached tokens) remains separately
auditable and is included in Harbor counters. This is live evidence of recovery,
not an APEX pass.

A fresh 30-step / 900-second APEX run reached seven native responses but exhausted
its 8,192-token response allowance on reasoning and ended without terminal
content. The incomplete-response guard raised; no grader score is reported.
This run needed no malformed-call recovery. Increasing a step limit does not
resolve a model's failure to deliver its final answer.

A second freshly catalogued free model, `openrouter/cohere/north-mini-code:free`,
ran four successful model responses and four tools before OpenRouter returned
HTTP 429: the shared free-tier daily allowance had **0/1,000** requests remaining.
A separate probe from the actual APEX grader image, using its LiteLLM proxy
provider with strict JSON schema and `reasoning_effort=medium`, hit the same
quota. Neither this trial nor the probe validates the APEX model judge. The
reported reset is **2026-09-09 00:00 UTC (September 8, 8 p.m. EDT)**. No paid
fallback or alternate subscription was used. All four new trial keys and the
judge-probe key were revoked; their disposable containers were removed.

The free quota blocked this checkpoint; the later user-authorized paid-route
follow-up is documented below. After reset, a fresh free-route
APEX trial with the retained driver, `apex=True`, `recovery=True`,
`max_steps=30`, `timeout=900`, and `max_tokens=16384` can use a fresh free
catalog selection. The verifier must use `REWARDKIT_JUDGE=litellm_proxy/<alias>`
and the scoped `LITELLM_PROXY_API_BASE` / `LITELLM_PROXY_API_KEY`, not a generic
OpenAI model mapping that rejects RewardKit's reasoning parameter locally.
Before promotion, require actual answer delivery, nonempty native termination,
real judge execution without an exception, and matching usage/artifact receipts.
Keep the prior failures; do not reuse a trial directory or manufacture an answer
from the model's retained reasoning.

Archipelago **Truncated Tools** also ran the copied Handbook task through the
real deterministic grader, with recovery disabled. Reward was **0.2778**,
0/3 complete rubrics passed. It mutated the workbook and sent simulated messages
but missed quarantine/H-Q and exact escalation wording. This establishes a
second native harness's sampled task execution, not task success.

Fresh regression verification: **247 passed, 7 optional native-runtime skips**,
including the actual pinned Archipelago loops with deterministic transports.
The command must explicitly select root configuration (`pytest -c pyproject.toml`)
when only package paths are supplied. Earlier package-root runs omitted the
root autouse environment-reset fixture and failed three existing local-runner
tests; the root-config rerun passed without changing those assertions or runner.
Python lint/format and typing (298 source files), web typing/lint, and wheel
runtime/catalog contents passed. The unrelated trial-extraction web fixture
requires a restrictive umask: with inherited `002` it hit the writable-parent
guard before the intended swap check; `umask 022` passed all 57 tests unchanged.
The full web rerun with `umask 022` passed **1,333 tests across 77 files**.

The simplify pass made one readability-only expression change (quality: 1;
reuse: 0; efficiency: 0). Shared retry utilities govern different transports and
failure semantics, so no generic retry abstraction replaced the bounded policy.
No security checks or source pins were removed. Following the repository's
explicit ruling, no unsolicited independent review was dispatched.

Representative packaging and scoped task/image/model admission remain separate
work. All ten custom API bindings stay gated; the catalog now describes the
sampled evidence instead of claiming no live trials exist. See the
[retained recovery evidence](../../docs/spike/benchmark-native-free-20260908/recovery-followup.json)
for exact settings, outcomes and artifact hashes.

For rollout, watch `runtime_status=incomplete`, native `failed`/`error`,
`recovery.discarded_response_count`, and gateway 429s. Healthy recovery has at
most two regeneration requests per native call, zero rejected-call executions,
and reconciled discarded usage. Disable the opt-in flag if those invariants
fail; keep API admission closed until retained pairing evidence is accepted.
This branch has not been pushed, deployed or promoted.

## Low-cost paid-route follow-up

The user authorized a cheap paid alternative after the free-tier 429. Fresh
OpenRouter catalog prices were checked through the existing model-catalog
feature: Qwen3.5-Flash at $0.065/M input and $0.26/M output; DeepSeek V3.2 at
$0.269/M input and $0.40/M output. Each task used a separate model-only LiteLLM
virtual key with a **$0.25 budget**, a 30-step / 900-second outer limit and
16,384 response-token cap. Provider price ceilings were explicit; there was
no automatic cross-model fallback. These are price observations, not guarantees
of future pricing or benchmark capability.

Qwen3.5-Flash reached seven native model responses before emitting invalid JSON
tool arguments on three successive attempts. The recovery policy withheld all
three and failed the run; no answer or grader score was produced. The gateway
snapshot at cleanup reported **$0.01500473** (nine logged requests), not a final
billing reconciliation. Two small probes from the actual grader base image
returned HTTP-successful but schema-invalid content, so this route is not
certified for judging. The native source and rubric were not changed to make
those responses pass.

DeepSeek V3.2 passed the same strict JSON-schema / `reasoning_effort=medium`
probe from the grader image. This establishes protocol feasibility only;
benchmark grading still requires actual evidence delivery and valid scores.

Its standard Loop trial reached twelve native responses with no malformed-call
recovery, then the next request was rejected at **174,745 input tokens** against
the model's **163,840-token** context limit. The cleanup-time gateway snapshot
reported **$0.10530120**. This is a context-limit failure, not an agent answer
or grader result. The follow-up uses the separately identified native Truncated
Tools variant rather than modifying Loop or shortening the benchmark rubric.

The Truncated Tools follow-up completed **24 native responses / 23 tool calls**
in **552.31 seconds**, with no malformed-call regeneration. Later prompts stayed
around 26–33k tokens instead of overflowing the provider window. The separate
verifier ran and returned raw reward **1.0**, and the gateway snapshot reported
**$0.09281084**, including 25 logged requests. **This is not an accepted pass.**

The required audit found `app/answer.md` in the collected archive with **zero
bytes**. The evidence builder explicitly reported `answer=None`. Although a
workbook was marked modified, a comparison against the collected pristine copy
found **zero changed cell values**; its auto-filter range changed from
`$A$6:$L$6323` to `A1:L6323`. That incidental workbook mutation bypassed the
no-output short circuit. The judge then cited verbatim text supposedly in
`answer.md`, including the expected accounts, which the empty file cannot
contain. Its rationale is unsupported by the evidence. The console final text
also ended with a promise to write `/app/answer.md`, but no subsequent tool call
delivered it; it was not included as the rubric's written answer.

Keep the raw Harbor score and judge rationale intact for diagnosis, but reject
this trial as benchmark-pass/admission evidence. Final-answer delivery and the
prose task's missing-deliverable grading guard need resolution before promotion;
do not rescue this historical run by copying its console answer into the archive
or manually replacing its score. No shared dataset, native source, rubric or
production admission guard was changed during these tests.

The three task-run snapshots total **$0.21311677 (about 21 cents)**; this excludes
the three small protocol probes and is not final reconciled billing. Every
trial/probe key was revoked and its disposable containers removed. The complete
[low-cost receipts and rejected-score audit](../../docs/spike/benchmark-native-free-20260908/cheap-followup.json)
retain task/source identity, settings, native/ATIF counts and artifact hashes.

Harness-limit clarification: `max_steps`, cumulative `token_budget`, response
`max_tokens`, and tool-output limits are distinct from the provider's per-request
context ceiling. Raising a harness budget cannot enlarge that ceiling. The
pinned Truncated Tools implementation also exposes optional
`context_trim_utilization` / `context_trim_floor`; this trial used its default
per-tool limits (200 lines / 32,768 characters), without enabling history trimming.

## Explicit answer delivery and prose-guard follow-up

Archipelago now supports the opt-in `final_answer_path` output contract,
disabled by default. After successful native completion it publishes a console
answer to the configured task-container file when that file is missing or empty.
An existing nonempty agent-authored answer takes precedence. Native JSON, ATIF
and Harbor metadata retain policy, destination, source, byte count and SHA-256;
the trajectory does not invent a tool call for this adapter-owned write. Delivery
errors preserve native usage/status and fail at the Harbor boundary.

All five native variants were exercised with delivery enabled and disabled in
the frozen runtime image. The Responses empty-output regression first reproduced
delivery of its `No text content` logging placeholder; delivery now reads actual
terminal assistant content and rejects that empty response. File checks cover
existing answers, UTF-8, whitespace, missing parents, symlinks, hardlinks and
special files. No source revision or dependency pin changed.

The copied prose-task verifier now requires nonempty prose regardless of
incidental file changes. Offline execution of the actual verifier demonstrated
four cases: the historical empty-answer/changed-workbook archive and a blank
answer both receive deterministic zero without judging; valid prose passes the
guard and reaches the explicit-judge requirement; invalid UTF-8 produces a
verifier error with no reward. This is a diagnostic patch for a `message_in_console`
task, not a generic rule for artifact-output tasks or a shared dataset release.
The original archive and historical 1.0 remain untouched.

A fresh DeepSeek run with the bridge and guarded verifier reached **30 responses /
30 tool calls**, then failed at the native step limit without a terminal answer.
Its final code-execution call returned `PermissionError` for `/app/answer.md`;
the collected file was empty, mode `0644`, owner/group `0:0`. The bridge therefore
did not publish, and the verifier did not run. The cleanup-time gateway snapshot
was **$0.11315581**, with its key revoked. See the
[delivery trial receipt](../../docs/spike/benchmark-native-free-20260908/delivery-followup.json).

The next isolated task copy explicitly asks for the native console response and
states that Harbor handles `/app/answer.md`, removing the conflicting direct-file
instruction. The shared dataset remains unchanged. A post-reset Ling free-route
probe reached Novita but returned HTTP 400 because structured outputs are not
supported; it is not usable as this RewardKit judge. A follow-up used Ling as
agent and a separate, model-only DeepSeek judge key capped at $0.03, with no
schema relaxation or automatic model fallback.

That follow-up completed in **307.21 seconds**, with **9 native responses / 16
tool calls**. It delivered **5,572 bytes** to `/app/answer.md`; the collected
bytes match both the native final answer and delivery receipt SHA-256
`e97832953e27e7fd51cdf28f63ad157bea0f5210d03516b5b3ec3dd3dfe1f78a`.
No company files changed. The verifier assembled a 5,693-byte evidence bundle,
ran its actual judge and finalized reward **0.0** without an exception.

This zero is grounded in the submitted answer: it credits Operating Checking
instead of the rubric's Accrued Expenses/2050 and proposes two January entries
instead of no more than one. The judge's cited statements are present in the
delivered prose. Accept this as sampled **integration evidence**, not a benchmark
pass or general judge qualification. The earlier empty-answer 1.0 remains rejected.

The free agent's cleanup-time gateway spend was **$0.00**; the separate judge's
was **$0.00140755**, from one request. Both keys were revoked and the disposable
trial containers removed. The free-agent key budget was $0.01, with a 45-step /
900-second outer limit and 16,384 response-token cap. See the
[console-delivery receipt](../../docs/spike/benchmark-native-free-20260908/console-followup.json)
and the retained task patches for exact settings, source/image/task hashes and
the altered output contract. Shared benchmark files and API admission are unchanged.
The patches use zero-context unified format; apply only to an explicit task copy
with `git apply --unidiff-zero`, after checking its source identity.

Final focused checks: **112 Python tests passed, 7 optional non-Archipelago
runtime probes skipped**; the Archipelago runtime probes ran, not skipped.
All four offline verifier regression cases passed. Python lint/format and typing
passed (299 source files), and the built wheel contains byte-identical runtime
helpers and catalog. OKF strict validation and impact/freshness checks also ran.

## Review notes

The simplification pass consolidated duplicate remote process cancellation.
The answer-delivery pass centralized its policy identifier; reuse and efficiency
checks found no further behavior-preserving changes worth making. The pass ran
locally because the repository's required Sonnet delegation route is unavailable
in this session. The Responses placeholder defect was fixed with a failing
native-runtime test before implementation, not by relaxing an assertion.
Broader transport consolidation, caching, log streaming and API-field removal
were not applied: they need explicit behavior/performance evidence or would
change the public contract. Typing and pagination-test defects found by the
checks were corrected without relaxing assertions. Upstream vendored code was
left byte-identical. No external code-review job, push, PR or deployment ran;
the repository retires unsolicited independent per-diff review.
