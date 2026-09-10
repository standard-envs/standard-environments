# Frontend test audit and retirement ledger

**Mode:** Test Quality Review
**Scope:** All 81 original Vitest files, eight Playwright specs, their configuration/dependencies, touched-test routing, and browser-specific Python support.
**Health Score:** 88/100 before fixes (balanced: two warnings and two suggestions). No coverage-percentage target.

Vitest already provides fast feedback. Retire browser infrastructure deliberately, delete proven low-signal checks, and retain distinct authorization, asynchronous state, redaction, and persistence contracts.

Test Suite Map:

```text
Before: 81 Vitest files, 1,381 executed tests; 8 Playwright files, 18 scenarios.
After:  82 Vitest files, 1,377 executed tests; 0 Playwright files.
Change: 13 Vitest tests removed; 9 authentication scenarios added.
Vitest includes node script/route integration and jsdom component tests.
Python server integration remains a separate required suite.
```

## Findings

### Warning

**T5 Coverage Illusion — single-row uniqueness and redundant determinism**
Symptom: `entity-chip.test.tsx` compares the same pure function invocation to itself; `client.test.ts` claims task-ID uniqueness using a one-row mock response.
Source: *The Art of Unit Testing* — test completeness; *How Google Tests Software* — change coverage.
Consequence: the one-row uniqueness check cannot establish list uniqueness. The direct palette determinism assertion duplicates the surviving component-to-palette binding check, which independently calls the mapper.
Remedy: remove these two checks; retain palette distribution, rendered palette binding, and exact HTTP-to-task identity mapping.

**T2 Test Brittleness — source text mistaken for behavior**
Symptom: four theme tests match literal CSS tokens/formatting; the real-corpus test greps the extractor source for a Python module name.
Source: *xUnit Test Patterns* — Behavior Verification and Fragile Test.
Consequence: valid stylesheet/source refactors fail without changed behavior; CSS matches do not establish rendered contrast or layout.
Remedy: remove the CSS checks with the browser-layout gap explicitly accepted; move exporter selection to the existing real subprocess command assertion.

### Suggestion

**T3 Test Duplication — repeated hint-ladder and layout cases**
Symptom: five later/earlier ladder checks revisit the same precedence and classification regions; shipped layout module membership is checked both directly and through the real validator.
Source: *xUnit Test Patterns* — Lazy Test and Test Code Duplication.
Consequence: extra assertions and fixtures create maintenance work without protecting a distinct branch.
Remedy: retain one complete scenario per rule as mapped below; remove six redundant tests.

**T6 Architecture Mismatch — obsolete browser build ownership**
Symptom: two lifecycle cases launch an API/database supervisor solely to wait at an artificial Next cold-build barrier; the browser runner owns yet another supervisor.
Source: *xUnit Test Patterns* — Slow Tests; *How Google Tests Software* — suite portfolio economics.
Consequence: the retired browser gate leaves large test-only process/build surfaces and cold-start costs.
Remedy: remove the Playwright launcher and tests, Next build/server branches and cold-build lifecycle cases; retain the real HTTP cache-isolation harness and its environment/database guards.

## Exact Vitest deletion decisions

| Removed case | Evidence and surviving coverage |
| --- | --- |
| `components/ui/entity-chip`: assigns the same entity a stable palette entry | Determinism is a valid guarantee, but the surviving rendered-palette assertion already checks the rendered value against a separate mapper call; realistic-roster palette spread remains. Removed as duplicate coverage, not because all repeat-call tests are tautologies. |
| `data/client`: has unique ids, because the list is keyed by them | `taskPageWire()` supplies exactly one item. Remaining visible-task HTTP test verifies the authoritative task UUID and mapped fields. Server uniqueness remains server-owned. |
| `data/real/index`: transports the server snapshot instead of querying trial evidence | Source-string assertion removed; `scripts/extract-gates` now checks the complete emitted `uv run --locked python -m ge_api.gate_snapshot --org apex-agents` command and published output. |
| `lib/hint-ladder`: reports a passing baseline when the empty environment scores | Surviving “fires the blocker when the caller reports the nop rung passing” adds the user-facing explanation to the same blocker outcome. |
| `lib/hint-ladder`: still lets the oracle blocker outrank the baseline one | Surviving “prefers the oracle blocker over the baseline blocker” exercises the same precedence. |
| `lib/hint-ladder`: tolerates a real but small rise as a genuine curve | Identical ladder already occurs in “treats an unknown baseline as unknown”; “clean monotonic rise” also checks the promote action. |
| `lib/hint-ladder`: does not misclassify the ceiling and floor cases as unresponsive | Exact ceiling/floor ladders already asserted by the named ceiling/floor cases, with actions and explanation. |
| `lib/hint-ladder`: still reports a blocker on an underpowered ladder | “keeps the oracle and baseline blockers exempt” protects the same low-count oracle branch plus the baseline branch. |
| `modules/layout`: builds both surfaces out of registered modules only | `it.each(Object.keys(LAYOUTS))` exercises the real validator for every shipped layout; separate unknown-module test proves rejection. The incidental “more than one module” count is retired. |
| `app/theme-contract`: all four CSS text tests | Exact color-token/source-shape assertions are retired; rendered visual contrast, native control theme and narrow-screen layout are accepted browser-only gaps. No claim that jsdom measures them. |

## Playwright retirement mappings

| Original spec | Disposition and surviving behavior | Explicit gap |
| --- | --- | --- |
| `api-harness.spec.ts` (1) | Delete duplicate HTTP scenario; `services/api/tests/test_task_list_cache_boundary.py` retains identical-URL principal isolation, repeated cache misses and private headers, plus private detail and failure responses. | Next readiness smoke only. |
| `fork-authoring.spec.ts` (1) | `tasks/page.test.tsx` covers fork submission/navigation; `tasks/drafts/[id]/workbench.test.tsx`, `instruction-editor/module.test.tsx`, `fork-comparison/module.test.tsx` cover revision saves and comparison. Python `test_authoring_api.py::test_revision_fenced_put_appends_and_reports_the_winning_revision` retains actual persistence. | Complete real-browser traversal across pages. |
| `model-selection.spec.ts` (1) | `openrouter-model-combobox.test.tsx` preserves selected model while hovering, filtering and keyboard browsing; launcher tests preserve exact selected target submission. | 390px overflow measurement and browser screenshot. |
| `gate-analyze-report.spec.ts` (1) | `tasks/[id]/gate-panel.test.tsx` “opens the retained analyze report from the completed check rung” exercises the actual report action and display. | Built-route/chunk integration. |
| `benchmark-graded-results.spec.ts` (1) | `benchmark-detail.test.tsx` retains “shows individual graded runs with zero grades, metadata, and exact links” plus paging/refetch tests. | Browser route traversal. |
| `benchmark-filters.spec.ts` (1) | `benchmark-filters.test.tsx` retains debounced discovery, task opt-in, facets, clear filters, URL/back navigation and stale-response protection. | Native browser history integration. |
| `task-run.spec.ts` (4) | `data/client.test.ts`, `data/hooks.test.tsx`, workbench run setup, trial-review, transcript/grade modules retain launch wire, polling, authoritative active-job recovery, metadata and permission behavior. Python `test_jobs_api.py::test_concurrent_sessions_replay_one_active_principal_task_job` retains actual concurrent deduplication; principal-scoped reads/terminal clearing also remain. | Two real browser tabs, reload/navigation, assembled lazy chunks. |
| `auth.spec.ts` (8, including three spoofed paths) | New `auth/routes.test.ts`, `auth/signed-out/page.test.tsx` and expanded `proxy.test.ts` preserve request-derived return paths, configured redirects, callback error redaction and signed-out guidance. Existing `auth-session.test.ts` and API route tests preserve page-render redirect and unauthenticated 401. | Actual AuthKit PKCE/cookie issuance, forged-cookie decoding and Next render/middleware integration; these are SDK/browser integration gaps, not certified by mocks. |

Dependency resolution removes `@playwright/test`, `playwright`, `playwright-core` and their exclusive `fsevents` version. No override or dependency upgrade remains; upstream Next/Vitest optional-peer declarations are metadata, not installed packages. `pnpm why @playwright/test playwright playwright-core` produces no dependency tree.

The deleted Python launcher is `p1_109_playwright.py`; its full runner test file is retired with it. `p1_109_harness.py` remains solely for live API/shared-cache tests: its Next ports, builds, tsconfig generation, CLI/barrier, browser suffix and mutation passthrough are removed. The two cold-build signal cases are retired; local-environment and database-target guards remain. No production API or persistence schema changed.

## File inventory and disposition

Every original and added Vitest file is listed below. Counts are runner-collected (including parameterization), not source-regex estimates. Durations are per-file intervals from the concurrent baseline run, useful for triage rather than independent benchmarks. “Keep” means no proven duplicate/tautology was established by inventory and risk review; similar assertions across layers are retained when they protect different failures. Representative first/last scenario labels make each retained surface inspectable.

| File under `web/` | Before → after | Baseline seconds | Disposition / retained scenarios |
| --- | ---: | ---: | --- |
| `scripts/extract-gates.test.mjs` | 6 → 6 | 1.08 | Keep; strengthen emitted-command assertion: refuses an empty or mis-scoped snapshot without changing checked output / rejects stale positional arguments before invoking the exporter or writing |
| `scripts/extract-trials.test.mjs` | 57 → 57 | 0.54 | Keep: scrubs escaped and structured auth material before stored bytes are written / never certifies an incomplete remediation publication as clean |
| `src/app/(app)/bench/page.test.tsx` | 1 → 1 | 0.00 | Keep: redirects to the benchmark list |
| `src/app/(app)/benchmarks/[id]/benchmark-detail.test.tsx` | 55 → 55 | 31.75 | Keep: selects benchmark tasks from checkboxes in the task column / reports a failed membership walk on the task list |
| `src/app/(app)/benchmarks/benchmark-filters.test.tsx` | 10 → 10 | 2.74 | Keep: debounces metadata search and explicitly opts into tasks / discards a pending keyword on back even when the committed keyword is empty |
| `src/app/(app)/benchmarks/benchmarks-index.test.tsx` | 16 → 16 | 0.84 | Keep: renders one card per benchmark, not grouped by sector / says nothing is visible rather than rendering an empty grid |
| `src/app/(app)/runs/benchmark-run-launcher.test.tsx` | 30 → 30 | 7.73 | Keep: keeps the retained gateway canary launchable outside the live proxy list / submits an exact three-task, four-round group and reuses its key after failure |
| `src/app/(app)/runs/run-groups-table.test.tsx` | 18 → 18 | 1.15 | Keep: renders partial evidence without treating provisional Harbor metrics as authoritative / cancels a nonterminal group, disables the action, and refreshes group state |
| `src/app/(app)/runs/run-link.test.ts` | 8 → 8 | 0.00 | Keep: sends an own live run back to its workbench, not to a half-written trial / never treats an unattributed run as the viewer's own |
| `src/app/(app)/runs/runs-surface.test.tsx` | 31 → 31 | 1.17 | Keep: groups runs in flight benchmark → task → runs / reports a failure as an alert rather than an empty table |
| `src/app/(app)/runs/stage-tone.test.ts` | 2 → 2 | 0.00 | Keep: tiers the five sandbox stages from waiting to working / falls back to the status tone when a run carries no stage |
| `src/app/(app)/settings/dataset-imports.test.tsx` | 5 → 5 | 0.37 | Keep: loads definitions without synchronizing and keeps blockers visible / keeps rows visible with pending and structured mutation feedback |
| `src/app/(app)/settings/settings-surface.test.tsx` | 4 → 4 | 0.23 | Keep: keeps credentials as the default and hides imports from non-admins / mounts imports without loading the vault for an admin |
| `src/app/(app)/tasks/[id]/gate-panel.test.tsx` | 7 → 7 | 0.20 | Keep: shows every fact with its own state / keeps a refusal next to the control that caused it |
| `src/app/(app)/tasks/[id]/inspect/task-inspector.test.tsx` | 31 → 31 | 2.16 | Keep: feeds alternate renderers the same task, manifest, runs, and permissions / links Run to the workbench for an identity that may launch |
| `src/app/(app)/tasks/[id]/workbench-run-setup.test.tsx` | 13 → 13 | 0.62 | Keep: renders exact job diagnostics instead of run setup before a trial exists / shows every harness with its route and disables the exact server refusal |
| `src/app/(app)/tasks/[id]/workbench.test.ts` | 23 → 23 | 0.13 | Keep: hides the not-applicable sentinel while retaining real run states / refuses to start on an emptied target list and says why |
| `src/app/(app)/tasks/drafts/[id]/compare/surface.test.tsx` | 1 → 1 | 0.13 | Keep: supplies the production gate action and coherent draft route intent |
| `src/app/(app)/tasks/drafts/[id]/workbench.test.tsx` | 14 → 14 | 1.50 | Keep: hides a lane that refuses draft subjects from the run-on select (229d) / shows the current revision and reload or retry guidance after a stale draft write |
| `src/app/(app)/tasks/page.test.tsx` | 12 → 12 | 1.01 | Keep: keeps only the current bounded visible page / hides writes and ignores stale fork success in the response navigation gap |
| `src/app/(app)/trials/[id]/trial-outputs.test.tsx` | 4 → 4 | 0.24 | Keep: resolves a unique relative final-answer link to its retained output / surfaces a direct manifest file alongside archived outputs |
| `src/app/(app)/trials/[id]/trial-review.test.tsx` | 13 → 13 | 0.81 | Keep: offers Analyze only for an owned completed API trial / keeps an unparseable trace as raw text |
| `src/app/api/ge/[...path]/route.test.ts` | 8 → 8 | 0.02 | Keep: forwards through the OIDC bridge with the session's bearer token / fails closed rather than serving the dev bridge outside local |
| `src/app/auth/routes.test.ts` | 0 → 4 | — | Replace/add auth coverage: starts sign-in through the configured callback and preserves a local return path / does not expose authentication routes in development identity mode |
| `src/app/auth/signed-out/page.test.tsx` | 0 → 2 | — | Replace/add auth coverage: explains that authorized work continues and provides a sign-in link / explains the recovery path for an unverified account |
| `src/app/error.test.tsx` | 2 → 2 | 0.08 | Keep: offers an accessible retry without exposing exception detail / keeps the global fallback inside an html and body document |
| `src/app/theme-contract.test.ts` | 4 → 0 | 0.00 | Delete source-text checks: keeps dense secondary text bright enough to scan / does not use the accent for light-mode section headings |
| `src/components/agent-selector.test.tsx` | 30 → 30 | 0.85 | Keep: offers another harness after the first target is selected / labels a null price by who pays: an API key is metered, a subscription is not |
| `src/components/app-shell.test.tsx` | 3 → 3 | 0.34 | Keep: keeps palette, theme, and identity controls on a click path / hides the dev identity switcher for a verified (production/OIDC) identity (ticket 403) |
| `src/components/file-tree.test.tsx` | 5 → 5 | 0.22 | Keep: starts collapsed and expands a directory on click / says so when the manifest is empty rather than rendering a bare table |
| `src/components/openrouter-model-combobox.test.tsx` | 41 → 41 | 1.71 | Keep: labels native anthropic API-key models with their provider and metered pricing / marks aria-selected on the chosen model, not the keyboard-active row (PR 236, CodeRabbit minor) |
| `src/components/run-setup.test.ts` | 14 → 14 | 0.18 | Keep: keeps a live-only pick that is fresh but outside the embedded snapshot (PR 236, Greptile P1) / lookup error leaves state unchanged: a rejected search never marks a delisting |
| `src/components/ui/entity-chip.test.tsx` | 3 → 2 | 0.02 | Prune: spreads a realistic roster across the palette / exposes kind and palette as inspectable design contracts |
| `src/components/ui/markdown.test.tsx` | 1 → 1 | 0.08 | Keep: renders document headings as structural text rather than accent text |
| `src/components/workspace-header.test.tsx` | 2 → 2 | 0.06 | Keep: sticks on scrolling surfaces by default / stays a normal grid row when its parent owns the layout |
| `src/data/authoring-client.test.ts` | 12 → 12 | 0.02 | Keep: loads a task whose taxonomy is awaiting backfill / deletes against the loaded revision and returns the surviving projection |
| `src/data/client.test.ts` | 70 → 69 | 6.00 | Prune: is the source of the web task identity and instruction / propagates a non-2xx response as an error |
| `src/data/dataset-client.test.ts` | 49 → 49 | 0.03 | Keep: returns all 73 publications across server pages without gaps or duplicates / keeps unfiltered reads compatible with an older datasets API |
| `src/data/dataset-pipeline-client.test.ts` | 5 → 5 | 0.01 | Keep: maps definition pages and sends the development identity / rejects malformed wire responses at the client boundary |
| `src/data/dataset-pipeline-hooks.test.tsx` | 5 → 5 | 0.10 | Keep: does not fetch pipeline pages when disabled / loads definitions through the enabled query |
| `src/data/fork-comparison-client.test.ts` | 25 → 25 | 0.03 | Keep: builds compact bundle deltas and isolates the task identity-only TOML change / maps credential and gate refusals to a typed adjacent remedy |
| `src/data/gate-checks.test.ts` | 15 → 15 | 0.01 | Keep: names all five facts, once each / has no opinion at all when there is no gate row |
| `src/data/hooks.test.tsx` | 67 → 67 | 5.91 | Keep: nests trial keys under the trial and criteria under the task / never hands a 5 MB single-step trajectory to the renderer whole (181) |
| `src/data/real/index.test.ts` | 9 → 8 | 0.04 | Prune: counts not_run from the same authoritative rows it ships / returns no cross-trial resource when durable identity is unavailable |
| `src/data/run-groups-client.test.ts` | 11 → 11 | 0.02 | Keep: exposes the complete retained retry reason registry / retries failed group slots through the operator boundary and retains response evidence |
| `src/data/run-groups-hooks.test.ts` | 15 → 15 | 0.14 | Keep: polls a queued page at the bounded cadence / ignores an active status retained on a superseded execution |
| `src/data/runs-client.test.ts` | 12 → 12 | 0.01 | Keep: requests complete grades only when explicitly enabled / reads its own route and carries the caller's scope |
| `src/data/trial-stream.test.ts` | 33 → 33 | 0.21 | Keep: reads a completed trial analysis report from its trial-owned endpoint / reports a void trial as a null reward with its exception type |
| `src/lib/api-transport.test.ts` | 20 → 20 | 0.03 | Keep: keeps a pending SSE body alive past the header deadline but cancels on disconnect / rejects mutation from a disallowed origin before forwarding |
| `src/lib/atif.test.ts` | 66 → 66 | 0.04 | Keep: both vendored trials are the same task run by different agents / keeps a loose result on a step with no calls at all |
| `src/lib/auth-config.test.ts` | 16 → 16 | 0.01 | Keep: rejects unsafe return path //attacker.test / accepts explicit deployment origins |
| `src/lib/auth-session.test.ts` | 5 → 5 | 0.02 | Keep: starts login in a route handler instead of mutating cookies during page render / ends the WorkOS session on a 401 instead of bouncing to sign-in, which AuthKit would answer with the same session (ticket 403) |
| `src/lib/cached-run.test.ts` | 2 → 2 | 0.00 | Keep: replays the selected agent rather than the first unrelated trial / does not pretend it can launch when that agent has no cached trial |
| `src/lib/credential-catalog.test.ts` | 19 → 19 | 0.03 | Keep: derives one option per provider, unioning the kinds across harnesses / still offers it from the roster, under its own name |
| `src/lib/failure-modes.test.ts` | 30 → 30 | 0.01 | Keep: joins the two gradings on rewardkit's stable criterion id / agrees with itself about singular and plural criteria |
| `src/lib/harness-routing.test.ts` | 16 → 16 | 0.01 | Keep: are offered only where the server listed them / blames a rejected operator key on the operator, not the caller (PR 262) |
| `src/lib/hint-ladder.test.ts` | 34 → 29 | 0.01 | Prune: keeps the oracle below L0, because it answers a different question / never reports `promote` for a ladder carrying no information |
| `src/lib/identity-store.test.ts` | 15 → 15 | 0.01 | Keep: is the contributor preset and is referentially stable / grants review only to admin |
| `src/lib/identity.test.ts` | 9 → 9 | 0.00 | Keep: contributor with canReview=false -> write true / review false / admin false / grants an admin review regardless of the stored flag |
| `src/lib/model-search.test.ts` | 17 → 17 | 0.01 | Keep: ranks an exact match ahead of a prefix match ahead of a substring match / empties the proxy catalog rows when unavailable but keeps the retained canary (ticket 169 §2) |
| `src/lib/nav.test.ts` | 5 → 5 | 0.00 | Keep: has no top-level Bench entry / shows Runs to every identity, not only the ones that can write |
| `src/lib/self-hosted.test.ts` | 8 → 8 | 0.01 | Keep: matches the server's slash-free alias shape and nothing else / floors the last-seen note and stays silent when never seen |
| `src/lib/task-toml.test.ts` | 6 → 6 | 0.00 | Keep: reads the environment and every declared MCP server / treats an unterminated array as empty rather than guessing |
| `src/lib/utils.test.ts` | 15 → 15 | 0.01 | Keep: resolves conflicting tailwind utilities to the last one / defaults `now` to the wall clock |
| `src/lib/verified-identity.test.tsx` | 1 → 1 | 0.02 | Keep: verified identity ignores dev localStorage and role mutation callbacks |
| `src/lib/verifier.test.ts` | 23 → 23 | 0.01 | Keep: reads the passing codex run / scopes no_answer to the zero, criteria-less dimension it came from |
| `src/modules/credential-vault/module.test.tsx` | 37 → 37 | 2.13 | Keep: lets the owner explicitly make a runnable credential the path default / falls back to a valid kind when the chosen provider does not advertise it |
| `src/modules/criteria-list/module.test.tsx` | 4 → 4 | 0.43 | Keep: renders nested RewardKit configuration as JSON instead of object coercion / rolls back and reports a rejected criterion save |
| `src/modules/failure-modes/module.test.tsx` | 11 → 11 | 0.30 | Keep: reports both agents and no voids / names the analyzer as the missing input when a finding is pending |
| `src/modules/fork-comparison/module.test.tsx` | 6 → 6 | 0.61 | Keep: renders compact field deltas instead of two raw bundle copies / keeps editing separate from the opt-in comparison |
| `src/modules/grade-panel/module.test.tsx` | 1 → 1 | 0.04 | Keep: keeps the threshold reward distinct from the judged mean and explains it |
| `src/modules/hint-ladder/module.test.tsx` | 14 → 14 | 0.22 | Keep: renders all five rungs with the oracle first / says nothing is measured when no rung has data |
| `src/modules/host.test.tsx` | 23 → 23 | 1.65 | Keep: hands over exactly the declared keys, and nothing wider / survives a layout whose tab index outruns the instance list |
| `src/modules/instruction-editor/module.test.tsx` | 3 → 3 | 0.27 | Keep: shares only the narrow authoring document contract / keeps guarding a newer edit when an older save finishes later |
| `src/modules/layout.test.ts` | 19 → 18 | 0.01 | Prune: workbench.default validates against the real registry / rejects a layout missing a name |
| `src/modules/registry.test.ts` | 46 → 46 | 0.25 | Keep: registers at least the four first-party modules / requires can_review -- not can_write -- for ground truth |
| `src/modules/self-hosted-servers/module.test.tsx` | 18 → 18 | 1.19 | Keep: renders a server row with kind, access, status, and model count / requires https and probes right after registering |
| `src/modules/trajectory-viewer/module.test.tsx` | 32 → 32 | 1.60 | Keep: renders the agent, model and schema version from the trajectory / survives a trajectory with no final_metrics and no timestamps |
| `src/modules/transcript-viewer/module.test.tsx` | 28 → 28 | 0.52 | Keep: shows model, token, cost, and measurement provenance / omits token counts for a step that carries none, even when configured |
| `src/modules/transcript-viewer/trajectory-turns.test.ts` | 8 → 8 | 0.00 | Keep: opens a turn at each non-agent step and keeps its beats inside it / returns nothing for an empty timeline |
| `src/modules/verifier-panel/module.test.tsx` | 20 → 20 | 0.44 | Keep: shows the real aggregate for a passing run / can be hidden when the gate is shown elsewhere on screen |
| `src/next-config.test.ts` | 1 → 1 | 0.00 | Keep: anchors the Turbopack root to the repository rather than process cwd |
| `src/proxy.test.ts` | 1 → 4 | 0.01 | Replace/add auth coverage: derives the protected return path from the request instead of spoofed headers: /tasks/other?private=true / keeps the access token server-side: no eager auth cookie |

## Validation

- Baseline `pnpm --dir web test --reporter=json`: **1,381/1,381 passed**, 81 files, 34.53 seconds locally. Slowest file was benchmark detail (31.75 seconds); timing is not a hosted CI claim.
- After pruning/replacements: **1,377/1,377 passed**, 82 files, 28.05 seconds locally. The small runtime delta is observational, not attributed solely to pruning.
- `pnpm --dir web type-check` and `pnpm --dir web lint`: passed.
- Retained harness isolation guards plus renamed full-gate alias contract: **3 passed** in 0.15 seconds.
- Mutation checks deliberately disabled request-derived return-header replacement, reflected callback credentials, and changed the extractor module: each focused suite rejected its mutation; original source restored in `finally`. Restored focused suites: **16 passed**, four files, 1.55 seconds.
- Retained live cache-isolation plus harness guards: **5 passed in 9.18 seconds**, using `GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_audit_frontend`. Initial child startup failed because it read the checkout `.env`; launching the current interpreter from the owned temporary directory fixed that demonstrated isolation defect. The harness now derives a separate `_cache_boundary` database from the agent database instead of discarding its name.

## Review

The two short-secret credential tests look similar but retain different provider/kind paths (default OAuth and OpenRouter API key); neither was removed. Registry duplicate-ID checks inspect the original manifest array before object collapse, so they are meaningful and retained. Fixture schema checks validate checked-in data and remain useful even when production parsing uses the same schema. Component callback assertions observe user intent at the component boundary; they are not automatically mock-only tautologies.

## Summary

This frontend slice retires browser execution and its exclusive infrastructure while preserving testable UI and server guarantees. Required CI runtime still needs hosted Python/setup evidence; this local Vitest result does not explain or close a six-hour pytest cancellation.

## Controller review

The initial label of the palette repeat-call check as a tautology was too broad: a
repeat-call check can detect nondeterminism. Its deletion is justified by the
surviving component binding check, which separately computes the same palette,
and the roster spread check; determinism tests elsewhere are retained.

## Hosted cap-test timeout follow-up

PR #309 at `8b5fdf43`, Actions run `34491886637`, web job `102920452159`,
passed 1,376 tests and timed out the remaining benchmark-detail test,
`removes rather than adds when a partially selected page cannot fit under the cap`,
at its existing 15-second limit. Its reported elapsed time was 20.807 seconds.

The three existing cap tests now find pagination buttons within the accessible
`Corpus pages` navigation. A document-wide button query otherwise considers the
hundreds of row action buttons and computes their accessible names. Checkbox
role queries and their visibility checks remain intact. An experimental switch
to document-wide label queries was rejected: those scans increased this case's
local duration from 4.194 to 4.893 seconds, with individual label lookups taking
about 1.8 seconds. Scoping pagination instead reduced two isolated runs to 1.153
and 1.169 seconds. These local comparisons diagnose query overhead; hosted
verification remains the CI gate's responsibility.

The below-cap case additionally waits for a destination-specific row after each
page change, because the header checkbox exists on both pages. It still selects
one of 50 rows, then 455 other rows, leaving 44 slots for 49 unselected rows. The
header must remain enabled and indeterminate, and clicking it must reduce the
selection from 456 to 455, leaving Task 1 and Task 2 unchecked. The
separate exact-500 and wholly unselected-page cases retain their original real
row counts and assertions. No timeout, fixture size, production code, or test
count changed.

Focused validation: all 55 benchmark-detail tests passed in 9.528 seconds of
file execution; the three cap cases took 0.969, 2.298, and 1.016 seconds. A final
isolated run after formatting passed in 1.169 seconds. The changed file's ESLint
check and `git diff --check` passed. Timing artifacts were captured under
`/tmp/ge-cap-{before,scoped,file-after,final}.json` for this local investigation.

## Broader control-query audit after hosted clear-selection timeout

The next hosted run, `34493737602` at `22f1a9c7` (web job
`102926764858`), passed all three cap cases above but timed out a different
unchanged test: `clears every explicit selection across pages with the Clear
selection action` reported 5.121 seconds against its existing 5-second limit.
The first fix addressed only three cases; this follow-up audited the same query
pattern across the complete benchmark-detail file.

All 15 corpus pagination lookups now use one helper scoped to the accessible
`Corpus pages` navigation. Four selection-control lookups use exact native-button
text followed by explicit role, accessible-name, and visibility assertions;
these controls have no named container to scope to. The taxonomy click in the
50-row filtered-selection test is scoped to the existing `Domains` group. No
document-wide button-role query remains in the 12 tests using `manyTasksPage`.
The remaining graded-run queries use a one-task fixture. The global negative
`Launch run group` assertion belongs to empty Runs history and remains global
so an unexpected launch control anywhere on that screen is still detected.

The clear-selection case now waits for Task 51 before selecting page two. The
pending-response regression still clicks the current header before resolving
the second-page request: the pagination helper only locates a control and never
waits for destination content. All scenarios, original assertions, row counts,
and timeouts remain unchanged; the only extra assertions verify the selected
buttons' semantics and visibility. No production code changed.

The newly failing case passed in isolation before editing at 0.958 seconds and
after editing at 0.494 seconds. A matched seven-case local run measured:

| Existing 50-row scenario | Before (ms) | After (ms) |
| --- | ---: | ---: |
| Partial-page indeterminate header | 482 | 290 |
| Accumulate/uncheck across pages | 623 | 408 |
| Select only the filtered page | 345 | 189 |
| Clear every explicit selection | 791 | 238 |
| Pending response cannot leak selection | 411 | 209 |
| Separate whole-benchmark selection | 334 | 188 |
| Clear whole-benchmark selection | 455 | 163 |

The complete focused file passed **55/55 tests in 7.478 seconds** of file
execution. Its clear-selection case took 0.237 seconds and the three cap cases
0.957, 2.059, and 0.988 seconds. Changed-file ESLint and `git diff --check` passed.
These are local measurements; they do not substitute for the next hosted CI
result. Local timing artifacts are `/tmp/ge-clear-{before,after}.json` and
`/tmp/ge-controls-{before,after,file-after}.json`.
