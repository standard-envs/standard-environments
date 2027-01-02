---
type: architecture
title: "UI Lab and Workbench Console Architecture"
description: "Frontend architecture for task authoring, bundle inspection, catalog administration, and live trajectory streaming."
resource: "web/src/components/task-sections/task-sections.tsx"
tags:
  - architecture
  - frontend
  - ui-lab
  - nextjs
  - workbench
  - sse-streaming
timestamp: "2026-10-12T00:13:34.463797+00:00"
status: stable
sources:
  - resource: "packages/ge-core/src/ge_core/live_trajectory.py"
  - resource: "web/src/components/team-analytics/team-facet-bar.tsx"
  - resource: "web/src/components/team-analytics/team-roster-disclosure.tsx"
  - resource: "web/src/components/team-analytics/workflow-table.tsx"
  - resource: "web/src/lib/workflow-scope-url.ts"
verified:
  - by: "codex/benchmark-grading-evidence"
    at: "2026-10-12T13:44:03Z"
    details: "Nine native APEX criteria and recorded explanations are visible; source-only rubrics remain read-only and report failures stay explicit."
    method: "Read the new retained rubric and report section against task projection, artifact catalog, grading-details endpoint and both panels; verified the supplied task and trial in the local browser."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T19:46:50Z"
    details: "Selection runs review round 5 (2026-10-11): the hold sentence says the picked list stays frozen until the picks next change, so a settled launch's result stays shown. Main (#823, #825, #826) merged in the same push. Earlier: Selection runs review round 4 (2026-10-11): the selection passage says picks past the cap refuse Configure instead of being cut, and that the open launcher waits for the page's other creates. Earlier: Selection runs review round 3 (2026-10-11): the pick sentence now says a blocked pick is cleared by its row or its page header and does not count against the cap. Earlier: Selection runs review round 2 (2026-10-11): the My tasks selection passage now says the launch submits the picked ids as a subset, the match refuses unrunnable picks, the picked list is frozen while held and the append retry waits for other creates. Earlier: Selection review fixes (2026-10-11): picks read from live rows, the launch hold, the create lock both ways, write access, and the server match. Earlier: Selection hold (2026-10-11): section 6 says the selection is held while a create or append is in flight, a failed same-size read ends the search, and names the My tasks and Forks columns. Earlier: Selection runs (2026-10-11): My tasks and Forks render through TaskSetTable with one selection, and Configure run reuses or creates a custom benchmark, then opens the launcher. The rest of the note was not re-read. Earlier: Shared task table (2026-10-10): section 6 says the dataset and custom benchmark pages render their task rows through one TaskSetTable component, and what its readiness chip does. Earlier: Run readiness (2026-10-10): the My tasks paragraph says task reads carry run_readiness, which no page renders yet. Earlier: Owner trust (2026-10-08): the My tasks paragraph names ge push uploads and the author-only trust route, with no page control. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: OKF sweep (2026-10-02): Rewrote the workbench, app selector and dataset console descriptions and the header diagram to match the pages: schema-driven form with a read-only task.toml preview and server-side preview validation, a plain-textarea instruction editor, server-derived image digest with a domain filter, Dataset imports in Settings, and RouteStub catalog and review pages. Review fix (2026-10-03, round 4): the validation bullet says Save changes checks the last returned preview and does not wait for one in flight. Earlier: Run readiness (2026-10-10): the My tasks paragraph says task reads carry run_readiness, which no page renders yet. Earlier: Header clears any pick (2026-10-11): section 6 says the custom page's header clears a selection even when its only pick turned unrunnable past the cap. Earlier: Over-cap launch (2026-10-11): section 6 says a held result stays shown past the cap and the launcher refuses an over-cap subset. Earlier: Result key (2026-10-11): section 6 says the held launch keys only the result, and every launch submits the live runnable selection. Earlier: Held launch and placeholder rows (2026-10-11): section 6 says placeholder rows add no blocked tasks and that both pages hold the launched selection. Earlier: Shared task table (2026-10-10): section 6 says the dataset and custom benchmark pages render their task rows through one TaskSetTable component, and what its readiness chip does. Earlier: Owner trust (2026-10-08): the My tasks paragraph names ge push uploads and the author-only trust route, with no page control. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: OKF sweep (2026-10-02): Rewrote the workbench, app selector and dataset console descriptions and the header diagram to match the pages: schema-driven form with a read-only task.toml preview and server-side preview validation, a plain-textarea instruction editor, server-derived image digest with a domain filter, Dataset imports in Settings, and RouteStub catalog and review pages. Review fix (2026-10-03, round 4): the validation bullet says Save changes checks the last returned preview and does not wait for one in flight."
    method: "Read the sentence against tasks/page.tsx (held); page.test.tsx's launch-through-a-refetch test covers the settle. The rest of the note was not re-read. Earlier: Read both sentences against tasks/selection-run.tsx (over, the fieldset) and tasks/page.tsx; page.test.tsx covers both. The rest of the note was not re-read. Earlier: Read the sentence against tasks/page.tsx selectionFor (pickedHere, room); page.test.tsx covers both. The rest of the note was not re-read. Earlier: Read the passage against web tasks/page.tsx (heldPicks) and selection-run.tsx; page.test.tsx covers the subset selection, the frozen list through a refetch for a launch and an append, and the held retry. The rest of the note was not re-read. Earlier: Read the My tasks paragraph against tasks/page.tsx (live, runnablePicks, creatingAny) and tasks/selection-run.tsx (launching, canCreate, locked); the page tests for each fail on e18ea9a39. Earlier: Read the My tasks paragraph against tasks/page.tsx (selectionFor, selectionHeld, column lists), tasks/selection-run.tsx (busy, onBusyChange) and findExactBenchmark; the hold test fails on 5f61347e7 and passes. Earlier: Read section 6 and the My tasks paragraph against app/(app)/tasks/page.tsx, tasks/selection-run.tsx, data/custom-benchmarks-client.ts (findExactBenchmark, appendOwnedTasks) and data/dataset-client.ts (fetchOwnTaskPage). Earlier: Read section 6 and the Benchmark discovery filters paragraph against components/task-set-table.tsx, benchmark-detail.tsx and custom-benchmark-detail.tsx. The rest of the note was not re-read. Earlier: Read that sentence against TaskRead and the detail route in routers/tasks.py and searched web/src for run_readiness (no hits). The rest of the note was not re-read. Earlier: Owner trust (2026-10-08): read the My tasks paragraph against routers/tasks.create_trust and cli/src/ge_cli/main.push; web/ was not changed. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: OKF sweep (2026-10-02): read the header diagram and the first three console sections against harbor-authoring-editor.tsx, app-selector.tsx, modules/instruction-editor/module.tsx, settings/dataset-imports.tsx, settings-sections.ts, catalog/page.tsx, review/page.tsx and services/image_spec.py. Review fix (2026-10-03, round 4): read it against the preview effect and the Save changes button in harbor-authoring-editor.tsx. Earlier: Store nothing, layer 4 (SN-U9, 2026-10-02): routers/tasks.py only dropped the bundle_root argument to submit_task_job; re-read the task console sections, nothing this note documents changed. Attestation only. Earlier: Read that sentence against TaskRead and the detail route in routers/tasks.py and searched web/src for run_readiness (no hits). The rest of the note was not re-read. Earlier: Read the sentence against custom-benchmark-detail.tsx (headerCannotFit, header disabled and indeterminate); the readiness test for it fails on b37dc11fa and passes. The rest of the note was not re-read. Earlier: Read the sentence against benchmark-run-launcher.tsx (overCap in the refusal chain) and custom-benchmark-detail.tsx (launchable); the launcher and custom-page tests fail on the previous code and pass. The rest of the note was not re-read. Earlier: Read the sentence against lib/held-launch.ts, benchmark-run-launcher.tsx (resultKey) and both detail pages; the three result-key tests fail on the previous code and pass. The rest of the note was not re-read. Earlier: Read the added sentences against benchmark-detail.tsx (blockedFrom, isPlaceholderData, heldLaunch), custom-benchmark-detail.tsx and lib/held-launch.ts; the identity-switch and held-launch tests fail on the previous code and pass. The rest of the note was not re-read. Earlier: Read section 6 and the Benchmark discovery filters paragraph against components/task-set-table.tsx, benchmark-detail.tsx and custom-benchmark-detail.tsx. The rest of the note was not re-read. Earlier: Owner trust (2026-10-08): read the My tasks paragraph against routers/tasks.create_trust and cli/src/ge_cli/main.push; web/ was not changed. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: OKF sweep (2026-10-02): read the header diagram and the first three console sections against harbor-authoring-editor.tsx, app-selector.tsx, modules/instruction-editor/module.tsx, settings/dataset-imports.tsx, settings-sections.ts, catalog/page.tsx, review/page.tsx and services/image_spec.py. Review fix (2026-10-03, round 4): read it against the preview effect and the Save changes button in harbor-authoring-editor.tsx. Earlier: Store nothing, layer 4 (SN-U9, 2026-10-02): routers/tasks.py only dropped the bundle_root argument to submit_task_job; re-read the task console sections, nothing this note documents changed. Attestation only."
    status: pass
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:13:34Z"
    details: "Create with tasks (2026-10-12): the My tasks selection passage says the benchmark is created holding the selected versions by one request, a refusal leaves no benchmark, and there is no Add the tasks retry. Earlier: Selection runs review round 5 (2026-10-11): the hold sentence says the picked list stays frozen until the picks next change, so a settled launch's result stays shown. Main (#823, #825, #826) merged in the same push. Earlier: Selection runs review round 4 (2026-10-11): the selection passage says picks past the cap refuse Configure instead of being cut, and that the open launcher waits for the page's other creates. Earlier: Selection runs review round 3 (2026-10-11): the pick sentence now says a blocked pick is cleared by its row or its page header and does not count against the cap. Earlier: Selection runs review round 2 (2026-10-11): the My tasks selection passage now says the launch submits the picked ids as a subset, the match refuses unrunnable picks, the picked list is frozen while held and the append retry waits for other creates. Earlier: Selection review fixes (2026-10-11): picks read from live rows, the launch hold, the create lock both ways, write access, and the server match. Earlier: Selection hold (2026-10-11): section 6 says the selection is held while a create or append is in flight, a failed same-size read ends the search, and names the My tasks and Forks columns. Earlier: Selection runs (2026-10-11): My tasks and Forks render through TaskSetTable with one selection, and Configure run reuses or creates a custom benchmark, then opens the launcher. The rest of the note was not re-read. Earlier: Shared task table (2026-10-10): section 6 says the dataset and custom benchmark pages render their task rows through one TaskSetTable component, and what its readiness chip does. Earlier: Run readiness (2026-10-10): the My tasks paragraph says task reads carry run_readiness, which no page renders yet. Earlier: Owner trust (2026-10-08): the My tasks paragraph names ge push uploads and the author-only trust route, with no page control. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: OKF sweep (2026-10-02): Rewrote the workbench, app selector and dataset console descriptions and the header diagram to match the pages: schema-driven form with a read-only task.toml preview and server-side preview validation, a plain-textarea instruction editor, server-derived image digest with a domain filter, Dataset imports in Settings, and RouteStub catalog and review pages. Review fix (2026-10-03, round 4): the validation bullet says Save changes checks the last returned preview and does not wait for one in flight. Earlier: Run readiness (2026-10-10): the My tasks paragraph says task reads carry run_readiness, which no page renders yet. Earlier: Header clears any pick (2026-10-11): section 6 says the custom page's header clears a selection even when its only pick turned unrunnable past the cap. Earlier: Over-cap launch (2026-10-11): section 6 says a held result stays shown past the cap and the launcher refuses an over-cap subset. Earlier: Result key (2026-10-11): section 6 says the held launch keys only the result, and every launch submits the live runnable selection. Earlier: Held launch and placeholder rows (2026-10-11): section 6 says placeholder rows add no blocked tasks and that both pages hold the launched selection. Earlier: Shared task table (2026-10-10): section 6 says the dataset and custom benchmark pages render their task rows through one TaskSetTable component, and what its readiness chip does. Earlier: Owner trust (2026-10-08): the My tasks paragraph names ge push uploads and the author-only trust route, with no page control. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: OKF sweep (2026-10-02): Rewrote the workbench, app selector and dataset console descriptions and the header diagram to match the pages: schema-driven form with a read-only task.toml preview and server-side preview validation, a plain-textarea instruction editor, server-derived image digest with a domain filter, Dataset imports in Settings, and RouteStub catalog and review pages. Review fix (2026-10-03, round 4): the validation bullet says Save changes checks the last returned preview and does not wait for one in flight."
    method: "Read against web tasks/selection-run.tsx (create) and data/custom-benchmarks-client.ts (createCustomBenchmark); page.selection-run.test and custom-benchmarks-client.test cover it. The rest of the note was not re-read. Earlier: Read the sentence against tasks/page.tsx (held); page.test.tsx's launch-through-a-refetch test covers the settle. The rest of the note was not re-read. Earlier: Read both sentences against tasks/selection-run.tsx (over, the fieldset) and tasks/page.tsx; page.test.tsx covers both. The rest of the note was not re-read. Earlier: Read the sentence against tasks/page.tsx selectionFor (pickedHere, room); page.test.tsx covers both. The rest of the note was not re-read. Earlier: Read the passage against web tasks/page.tsx (heldPicks) and selection-run.tsx; page.test.tsx covers the subset selection, the frozen list through a refetch for a launch and an append, and the held retry. The rest of the note was not re-read. Earlier: Read the My tasks paragraph against tasks/page.tsx (live, runnablePicks, creatingAny) and tasks/selection-run.tsx (launching, canCreate, locked); the page tests for each fail on e18ea9a39. Earlier: Read the My tasks paragraph against tasks/page.tsx (selectionFor, selectionHeld, column lists), tasks/selection-run.tsx (busy, onBusyChange) and findExactBenchmark; the hold test fails on 5f61347e7 and passes. Earlier: Read section 6 and the My tasks paragraph against app/(app)/tasks/page.tsx, tasks/selection-run.tsx, data/custom-benchmarks-client.ts (findExactBenchmark, appendOwnedTasks) and data/dataset-client.ts (fetchOwnTaskPage). Earlier: Read section 6 and the Benchmark discovery filters paragraph against components/task-set-table.tsx, benchmark-detail.tsx and custom-benchmark-detail.tsx. The rest of the note was not re-read. Earlier: Read that sentence against TaskRead and the detail route in routers/tasks.py and searched web/src for run_readiness (no hits). The rest of the note was not re-read. Earlier: Owner trust (2026-10-08): read the My tasks paragraph against routers/tasks.create_trust and cli/src/ge_cli/main.push; web/ was not changed. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: OKF sweep (2026-10-02): read the header diagram and the first three console sections against harbor-authoring-editor.tsx, app-selector.tsx, modules/instruction-editor/module.tsx, settings/dataset-imports.tsx, settings-sections.ts, catalog/page.tsx, review/page.tsx and services/image_spec.py. Review fix (2026-10-03, round 4): read it against the preview effect and the Save changes button in harbor-authoring-editor.tsx. Earlier: Store nothing, layer 4 (SN-U9, 2026-10-02): routers/tasks.py only dropped the bundle_root argument to submit_task_job; re-read the task console sections, nothing this note documents changed. Attestation only. Earlier: Read that sentence against TaskRead and the detail route in routers/tasks.py and searched web/src for run_readiness (no hits). The rest of the note was not re-read. Earlier: Read the sentence against custom-benchmark-detail.tsx (headerCannotFit, header disabled and indeterminate); the readiness test for it fails on b37dc11fa and passes. The rest of the note was not re-read. Earlier: Read the sentence against benchmark-run-launcher.tsx (overCap in the refusal chain) and custom-benchmark-detail.tsx (launchable); the launcher and custom-page tests fail on the previous code and pass. The rest of the note was not re-read. Earlier: Read the sentence against lib/held-launch.ts, benchmark-run-launcher.tsx (resultKey) and both detail pages; the three result-key tests fail on the previous code and pass. The rest of the note was not re-read. Earlier: Read the added sentences against benchmark-detail.tsx (blockedFrom, isPlaceholderData, heldLaunch), custom-benchmark-detail.tsx and lib/held-launch.ts; the identity-switch and held-launch tests fail on the previous code and pass. The rest of the note was not re-read. Earlier: Read section 6 and the Benchmark discovery filters paragraph against components/task-set-table.tsx, benchmark-detail.tsx and custom-benchmark-detail.tsx. The rest of the note was not re-read. Earlier: Owner trust (2026-10-08): read the My tasks paragraph against routers/tasks.create_trust and cli/src/ge_cli/main.push; web/ was not changed. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: OKF sweep (2026-10-02): read the header diagram and the first three console sections against harbor-authoring-editor.tsx, app-selector.tsx, modules/instruction-editor/module.tsx, settings/dataset-imports.tsx, settings-sections.ts, catalog/page.tsx, review/page.tsx and services/image_spec.py. Review fix (2026-10-03, round 4): read it against the preview effect and the Save changes button in harbor-authoring-editor.tsx. Earlier: Store nothing, layer 4 (SN-U9, 2026-10-02): routers/tasks.py only dropped the bundle_root argument to submit_task_job; re-read the task console sections, nothing this note documents changed. Attestation only."
    status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/agent-roster.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/architectures/conversion-import-boundary.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/task-toml.md"
supersedes: []
covers:
  - "web/src/lib/task-forks.ts"
  - "services/api/src/ge_api/services/task_tree.py"
  - "web/src/app/(app)/tasks/[[]id]/workbench.tsx"
  - "web/src/app/(app)/trials/[[]id]/trial-review.tsx"
  - "web/src/data/trial-stream.ts"
  - "web/src/data/trial-verifier-query.ts"
  - "services/api/src/ge_api/routers/tasks.py"
  - "web/src/app/(app)/tasks/[[]id]/inspect/page.tsx"
  - "web/src/components/task-sections/task-sections.tsx"
  - "web/src/components/task-sections/task-sections.module.css"
  - "web/src/components/file-tree.tsx"
  - "web/src/components/page-size-select.tsx"
  - "web/src/components/run-folder.tsx"
---

# UI Lab and Workbench Console Architecture

## Frontend Overview and Stack

Workspace headers and diagnostic copy omit internal SPEC references; the benchmark index is titled “Benchmark Library”.

Workspace (`/tasks`), Harnesses, MCP, the Library and Community benchmark lists, Campaigns and Settings use a visually hidden page heading. Desktop (`md+`) renders a persistent `240px` left sidebar (`AppSidebar`, [ADR-0132](../adrs/adr-0132-persistent-left-navigation.md)) with zero global top navbar, and mobile (`< 768px`) renders a `48px` header with a HeroUI v3 navigation `Drawer`. On `/settings`, the left sidebar switches to contextual Settings mode with `Back`, grouped Account / Workspace / Administration links, `Analytics choices` (when analytics is configured) and the role chip above the bottom-left account menu (`UserProfileMenu`).

Detail pages that use `WorkspaceHeader` keep the title, metadata and actions together. A back link and breadcrumb replace the tile when a return destination is provided. A page's fixed blurb is the title's tooltip, and a visually hidden span beside the title gives the same text to assistive tech through `aria-describedby` (2026-12-03, STA-291). Text read from the page's own data, a benchmark's description and an analysis's producer line, sits on a line under the masthead.

The user interface of `general-environments` (`web/`) is built on Next.js (App Router), React 19, Tailwind CSS, and Server-Sent Events (SSE). It provides a cohesive suite of interactive engineering consoles designed for task authoring, benchmark exploration, real-time agent observability, and catalog administration.

Full-height layout frames use `overflow-clip`, never `overflow-hidden`. They are the app shell and `main` in `app-shell.tsx`, the docs dock, the Task QA workspace (`conversation.module.css`), and each page frame or split grid that holds a header or tab row above a scroll pane (Settings, trial review, bench trial, both workbenches, the custom benchmark QA view and the docs editor). An `overflow: hidden` box is still a scroll container, so Chrome's `scrollIntoView` and focus reveal can scroll it. Absolutely positioned `sr-only` labels use the positioned shell as their containing block, which made the shell overflow (3880 px against a 900 px viewport on Settings), and with `overflow-hidden` every reveal moved the app header off screen. Every clipped frame also carries `min-w-0` and `min-h-0`: a clip box is not a scroll container, so a flex or grid item's automatic minimum size returns to its content (in Chrome a `1fr` item grew from 300 to 1200 px without them). Split rows whose columns have pixel floors (trial review, bench trial and the task workbench) are horizontal scroll panes (`overflow-x-auto`) instead: with docs open on a 1024 px screen the app pane is about 614 px against the trial split's 741 px of floors, and a clipped row would leave a focused control in the right pane off screen. A clipped grid frame declares its column (`grid-cols-1`). With rows only, its one implicit column takes the widest child's minimum width. On the task workbench, the toolbar's 1068 px of chips and buttons widened the split row and footer under it past a 613 px pane. Fixed-height `workspace-header` toolbars scroll sideways (`overflow-x-auto`, as the bench trial's already did) or wrap (`flex-wrap`, as trial review's does), so focus reaches a control past the pane's edge. The task workbench has no footer strip. The Harbor checks report card opens as a fixed overlay on `document.body`, because a header with a blur or transform contains its fixed children and its 45px height would clip the card (the header's own blur went on 2027-01-01, ADR-0131). `WorkspaceHeader`'s title column keeps a 230 px flex basis (`flex-[1_1_230px]`) so wide action bars wrap under it on narrow windows instead of squeezing the title and description, and no `cn()` call combines unconditional class strings where `tailwind-merge` drops an earlier token, counting unquoted object keys and skipping statically `false` entries (2026-11-19, #2168: `basis-[230px] flex-1` stripped `basis-[230px]`). `web/src/components/layout-frames.test.ts` checks all six rules across every TSX class string and CSS module.

```
+-----------------------------------------------------------------------------+
|                          GENERAL ENVIRONMENTS UI LAB                        |
|                                                                             |
|  +---------------------------+  +----------------------------------------+  |
|  | Task Authoring Workbench  |  | MCP catalogue                          |  |
|  | - Schema-driven form      |  | - Browse server sources                |  |
|  | - Read-only task.toml     |  | - Download source archives             |  |
|  | - Server-side validation  |  | - Copy task configuration              |  |
|  +---------------------------+  +----------------------------------------+  |
|                                                                             |
|  +---------------------------+  +----------------------------------------+  |
|  | Live Trajectory Streamer  |  | Dataset Imports (Settings, 117)        |  |
|  | - Multi-agent SSE feed    |  | - Catalog snapshot sync                |  |
|  | - Tool call inspections   |  | - Pipeline runs: start, cancel         |  |
|  | - Real-time reward scoring|  | - /review: route stub                  |  |
|  +---------------------------+  +----------------------------------------+  |
+-----------------------------------------------------------------------------+
```

## Primary UI Lab Consoles

### 1. Task Authoring Workbench (Ticket 131)
The Task Authoring Workbench (`web/src/app/(app)/tasks/`) provides a full visual authoring environment for Harbor evaluation tasks:
- **Run discovery**: published-task and draft workbenches re-read the active job when one of the viewer's runs appears, finishes or goes (a `user_runs:` live event, `okf/architectures/live-events.md`), and the shown job when it changes (`job:`). The web lookup asks `GET /jobs/active` with `empty_if_idle=true`, so no active run answers 204 and the page shows Set up a run; a request without it still answers 404 with the no-active-job detail, and the page reads that the same way (2026-12-12, STA-875). Launching from the page refreshes discovery immediately; a run started elsewhere appears as soon as its job is written. An exact-run page skips discovery and stops listening to its job once terminal. On a run someone else started, an account that is not an admin gets New run and no Cancel (2026-12-08, STA-598).
- Recheck readiness in Set up a run refreshes the lane picker on both task and draft workbenches.
- **One launcher for single agents and teams (STA-1766)**: `EmptyRun` (`/tasks/{id}`) and `BenchmarkRunLauncher` (My
  Benchmarks and a Tasks selection) are the only two run forms. `useTeamLineup` (`components/team-lineup.tsx`) tells each
  which selected versions name their own agents, and `TeamLineup` fills the Agent section with their seats. It reads
  `POST /tasks/team-plans` for versions tagged `team-harness`, and `GET /tasks/{id}/start-env` for those the viewer added
  that are tagged `team-harness` or `start-sh`, or for a lone version whatever its tags, since one indexed before the tag
  can still start its own agents. That second read answers only for a version launched by its `start.sh` (ADR-0098). An
  untagged version keeps the ordinary form while it is asked. A selection with none of these sends neither read.
  - **What it sends.** `teamJob` and `teamGroupRun` send an ordinary team launch (`team_lineup`), and the API gives it the
    launcher that `task.toml` names. The page never says which. `start_sh.env` goes along only when a name was filled, or
    when the script grades and a judge was picked.
  - **One lineup.** Picks are held by seat name for every selected team, and `sharedOffer` narrows the choices to what each
    package takes. With several tasks selected, a seat nobody picked for reads Set by each task and names no setup, so a
    row stays one line for any number of tasks, and a change of login alone keeps each task's model. Lineup for gives one task its own copy, and Use the shared lineup drops
    it. A shared pick that one task cannot take, or can take only without its login, holds the launch and is named; it is
    never dropped silently. A task's own lineup stays with it when it is the only team left selected.
  - **A seat's editor.** It opens beside the list, on the ordinary `AgentSelector` card filled with what the seat runs
    (`suggested`): the card is not filled in, judged or removable, and becomes a pick only once the person changes it.
    `withNamedProxies` adds the CLI proxies a launch takes by name (`named_proxies` on the roster row), which no other form
    lists. A seat on a CLI that no harness runs shows its setup and a Credential list instead.
  - **Run groups.** `launches()` returns one entry for each set of teams with the same kind of launcher, grader, roster and
    picks, because `plan_group` and `_resolve_package_group` refuse a group that mixes them. The benchmark form adds one for the ordinary
    tasks, splits Max concurrent trials between them all (`capShare`), and submits them in turn, each under its own key. A
    retry sends only the ones that did not start. The browser keeps a SHA-256 of an unanswered request, not its text, which
    can hold a value the user typed.
  - **Lanes.** `fitsLane` reads `supports_team_harness` and `supports_start_sh` from the lane row. `teamLane` opens a team on
    the first lane that can run it. The task page lists only such lanes, and the benchmark form disables the others as
    "does not run teams".
  - **Settings.** `TeamNames` has one row (a saved login or a typed value) for each `.env.example` name on a live line that
    nothing else fills, under Execution. The team's proxy never has one, since the launch takes it from the agents' picks or
    the vault, and a commented name has none. One answer goes to every selected package that asks for that name, and the
    row names them. Exact arguments (STA-1669) and a name added by hand are API and CLI only.
  - **Judge.** `startShJudge` keeps the picker to what a package's grader can take. Where the site grades
    (`startShSiteGrades`: `site_grades` is true, `siteCanGrade` sees a separate verifier and no `[[steps]]`, no filled name
    forces the script, and a complete pick covers `verifier_required_names`; STA-1597) it is the ordinary picker, and the judge goes in
    `env` and `judge_credential_id`. Otherwise it goes in `start_sh.env`, with no login filled in. The unset option reads Task
    default when the script grades or `verifier_required_names` is not empty (`startShUnsetTaskDefault`).
  - **Retries.** Automatic retries start at 0 while a selected version starts its own agents, since a retry runs and bills
    the whole team again, and at 1 otherwise.
  - **Refusals.** A failed read shows Retry and holds the launch, unless the version starts its own agents, which can launch as
    written. A prompt comparison refuses a team task by count. Drafts and published dataset pages keep the agent picker: the
    API runs stored versions only, and no dataset holds a team task.
- **What the team panel leaves out for a start.sh run** (`lib/start-sh-picks.ts`; `gcpbatch`, the one lane that runs it):
  every harness that no agent of the package's roster uses (`TeamSeatPicker`'s `harnesses`, STA-1736), since the package
  starts its agents itself;
  an agent nobody changed shows the package's CLI, model and effort, and Task default as its login. A changed one keeps
  Task default until a login is picked, also when several fit and an ordinary card would ask for one, and names an effort
  only once one is picked. Its effort list says what leaving it alone means (`startShRow`): Task default, with the
  package's effort, on the agent's own CLI, Harness default on another CLI until a login is picked, and otherwise it
  asks for one. With a login picked the list holds the levels that both the CLI and the model have, as the launch takes
  no other, and is not shown for a proxy's model that lists none. On a key or a sign-in such a model leaves the CLI its
  own levels, where it does not take them from the model.
  `startShRefusal` asks what the launch asks, the pick as it stands and then as its agent runs it. The form's Run waits
  while an agent with a login has no model, or its line is about its effort; the words stand beside Run after the
  agent's name. Its other lines, such as a model list that could not be read, hold nothing, because the launch reads
  that list itself. An agent on the package's own login is not judged. A harness or judge picked before the
  option went on keeps the login shown beside it, also one the ordinary panel filled in by itself. A harness the viewer
  has no login for is unavailable, as in an ordinary launch. The panel hides what the launcher could not use:
  - every launch option but effort and the platform-funded and self-hosted routes (`startShRow`);
  - for an agent, each login absent from `GET /tasks/{id}/start-env` for its CLI. A saved gateway
    key is offered for a declared seat in `gateway_seats` when the CLI is in the key's `gateway_clis`.
    The author can keep the task harness or choose a compatible gateway model on the card;
  - each judge that needs no saved login, such as a self-hosted one, and where the script grades each other one only our
    gateway serves, whose route prefix holds a `/` (`graderCanCall`);
  - for the judge, where the script grades, each login the same answer does not list (`judge_logins`), because the
    stored task's verifier network does not allow its address or it cannot be written as plain variables. A
    `task.toml` Harbor cannot read lists none. A judge picked while the option is on then starts on Task default.
- The retained-run toolbar wraps its grading actions within the run pane, including Recheck readiness.
  The workbench places the shared grading control's judge picker in a scrollable panel
  that stays reachable when task.toml shares the pane.
  The panel lives in the workspace below app dialogs and becomes inert with the workspace when documentation opens as a dialog.
- **Schema-driven config form and read-only `task.toml` preview**: `HarborAuthoringEditor` (`tasks/drafts/[id]/harbor-authoring-editor.tsx`) builds its controls from the server's authoring schema and stages edits as config operations; the `task.toml` section is a read-only `<pre>` of the previewed result, and a staged change is written only by the compile call. A text-file editor handles the draft's other files. The fields come from `components/harbor-config-fields.tsx`: a present table renders as a group of its own fields, and each row of an array of tables (each `[[steps]]` entry, for example) as its own group, with the whole array still editable as JSON. A `set` whose parent table is missing is sent as a `set` of the deepest table that exists with the value nested inside it, because the compiler refuses a path whose parent is absent; each operation is built against the saved config plus the operations staged before it.
- **task.toml beside the run (`/tasks/{id}`)**: the `task.toml` button in the Task definition header shows `TaskTomlPanel` (`components/task-toml-panel.tsx`) in the lower half of the run pane, below Set up a run or the run tabs, and `?toml=1` keeps it open. The panel lists every schema section with its value or schema default, then the raw file, from the `task_toml`, parsed `config` and `verifier_modes` the `GET /tasks/{id}/workspace` read returns. Beside the task's and each step's `environment_mode` it shows the mode Harbor will run (`runs separate`), and says when a step with no mode of its own inherits the task-level `[verifier]`; that note is hidden while edits are staged, because it describes the saved file. When the viewer may save the task privately (the Edit button's rule), each field has Edit. The panel keeps one edit per field and derives the compiler's operations from them in order, so unsetting a field the saved file never had drops that edit instead of staging a remove, and an edit beneath a table a staged set creates joins that set's value, because the compiler refuses overlapping paths (the draft editor stages the same way); staged edits are saved by Save as new version, which opens the task's draft, compiles the staged operations, saves the draft as the next private version and opens it. The save is refused, with a link to the draft, when that draft's digest differs from the task's, meaning it already holds other unsaved edits. Public and reviewed tasks show the panel without Edit.
- **Instruction editor**: the `instruction-editor` module (`web/src/modules/instruction-editor/module.tsx`) is a plain textarea for `instruction.md`. It autosaves after a short delay and on blur, with a canary-GUID provenance hint and an unsaved-changes warning; it has no preview or variable hints.
- **Server-side validation**: the editor sends staged operations to `previewDraftAuthoring` (debounced 350 ms) and shows the returned diagnostics. Save changes is disabled while the last returned preview is invalid. It does not wait for a preview still in flight: `preview.valid` keeps its previous value during the 350 ms debounce and the request, so a newly staged operation can be submitted before its own preview returns; `compile_draft` (`services/api/src/ge_api/services/authoring.py`) checks the operations again on the server. The browser runs no schema or AST validator.
- **Fork lineage filter**: `GET /tasks?forked=true` returns only tasks with a `forked_from_digest` (`false` excludes them), so a list of forks follows lineage and keeps a fork its author later shared. `GET /tasks?organization=true` returns the private tasks teammates made in the caller's shared organization ([Organizations](organizations.md)).

### 3. Dataset Imports Console (Ticket 117)
The admin-audience "Dataset imports" section of Settings (`web/src/app/(app)/settings/dataset-imports.tsx`) publishes catalog datasets through the Temporal pipeline:
- **Catalog snapshot**: "Sync catalog" reads the configured local catalog file and reports active and blocked counts and the catalog digest.
- **Definitions and runs**: a paged definition table (readiness, source, blockers) starts a publication run, and a paged run table shows status and offers Cancel or Retry cancel.
- **Route stubs**: `/review` under `web/src/app/(app)/` is a `RouteStub` page that describes the intended surface; no console sits behind it, and the web has no private-MCP promotion control. The nav row stays and is never shown (#2475), so the stub refuses the URL for every identity. A missing row would open the page.

### 4. Streaming Trajectory Console (Tickets 137, 414)
Provides real-time tool telemetry for active evaluation trials on every lane:
- **Degraded preview** (STA-1681). While the stream reports `degraded`, Transcript and Live log keep one warning with the latest reason as steps arrive. Recovery clears the warning. A restart clears the previous execution's steps and stream state. If the connection fails permanently after an update, the disconnect reason replaces the warning.
- **Trace filenames**: the trial's Traces list wraps long filenames within their flex column, keeping the kind and size label and download control readable on narrow screens.
- **One stream contract**: the transcript viewer reads the trial stream (`/trials/{id}/stream`) whose steps were already folded into `.ge-live/` batches, by the worker on the docker lane and by the agent VM on the batch lanes, where the API reads them from the lane's bucket (ticket 445); the browser holds no projector of its own since 414 layer 4. Steps are merged and sorted by `step_id` (`mergeSteps`), so a late batch never lands above an earlier one, and the `state` event's `live_tier` says whether the rows are parsed or the raw floor. A `reset` event (448, a retried VM) clears the merged steps and cursor before the retry's own arrive (`hooks.ts`); ticket 450 adds a relay-only `restart` field to `LiveStepBatch` marking the boundary object a retry that dies before its own first step still gets, so the same `reset` still fires -- the console's `step`/`reset` contract and `hooks.ts` handling are unchanged.
- **One row per thing that happened** (principal, 2026-09-16, from an approved prototype): every tool call is its own line marked by a wrench, with the tool's name, what it was given (the command, or the arguments as key=value) and the result's status and size, its input and result one click away and a failing result in the error tone; thinking is one collapsed line marked by a brain with a visible `Show`/`Hide` button (enabled on both `workbenchLayout` and `trialReviewLayout`, expanding on click); the user's request carries a person, system context a document, the agent's narration a speech mark, rendered as markdown. Nothing collapses behind a count. Raw-floor output renders inline, in sequence, never as a pane apart.
- **No agent message is cut** (live tail, recorded trial transcript, trial traces panel and the task page job tail, every lane): the browser holds every step's text whole and never replaces it with an "omitted", "not shown" or "tail only" note, caps the rows of a step or a transcript, or refuses a trajectory by size. A body mounts when its row is expanded, in a fixed-height scrolling box, so a collapsed row costs one line; prose over 64 KiB shows as plain text in that box instead of markdown, which measured 22 s at 500 KB on a dev build. Credential-shaped spans are masked when a body mounts (`redactSecrets`, applied in the viewer, not on collapsed rows): masking changes characters and never the length. Argument objects are masked as data when converted. Measured on a dev build: a 25 MB tool result expands in 1.7 s. Rows mount in segments of 200 (`segmentTimeline`, `LazySegment`) as they come within about two screens, and stay mounted once shown: mounting every row froze Chrome for 9.1 s at 20,000 steps and 25.8 s at 50,000 (1,000,000 DOM nodes, 891 MB heap), and segmented, 50,000 steps open in 0.3 s (2,574 nodes, 87 MB). Every step stays loaded and scrollable, nothing is capped, a long turn's later segments carry a "(continued)" header, and the browser's find-in-page only finds rows already mounted. The live-follow key hashes each field's length and its first and last 64 characters, so a collapsed result is never copied or scanned whole. Benchmark agents' own truncation (the `archipelago-loop-truncated-tools` variant) is upstream policy and is recorded as the model saw it. The worker's live tail follows the same rule: the codex, codex-exec, claude-code, goose, grok-build and universal projectors write every message, tool input and tool result whole (no `omitted_note`, per-field cap, pending-byte limit, line limit or 10,000-step budget), the publisher reads the opening instruction whole (one larger than the stream file pauses the view before it is read, since it could never be appended), and a step larger than a batch is appended in its own batch. A poll still reads at most 1 MiB and carries a longer line whole into the next poll (pacing, not a cut). The one remaining bound is the live stream file at 64 MiB (`MAX_LIVE_STREAM_BYTES`, measured in the threat model note); a source the tail cannot follow past it shows "live view paused; full text when the run ends" instead of "unavailable". Measured worker peak RSS while tailing one message: codex 5 MB +18 MiB and 25 MB +199 MiB, goose 25 MB +359 MiB, raw text 25 MB +1.1 GiB because every publish re-reads the stream file. The goose cost came from holding each streamed delta as its own string, so the goose, grok-build and universal (Kimi, Antigravity) projectors join every 4,096 deltas into one through the shared `join_loose_parts` (`PENDING_JOIN_PARTS`): 25 MB of 8-character deltas measured 172 MiB held separately and 24 MiB joined, and the turn stays one step. The universal projector joins text only once a short or space-ended piece shows the pieces are fragments, so whole paragraphs keep their blank-line breaks.
- **Turns and following**: turn headers stick while scrolling and the active turn carries the live dot; the view follows the tail while the trial runs until the reader scrolls up, and a pill returns them and counts what arrived meanwhile. The transcript, the Live log and the Logs tab follow by one rule (`web/src/lib/follow-end.ts`): a view stops following only when a scroll moves it up and leaves it 40 px or more from the end, so new lines that land before the view's own scroll is read do not stop it. When its scroll box changes size, the Live log, and a transcript that was open while its run ran, put a reader who is still following back on the end. A transcript that was open while its run ran puts a reader who is still following on the end in the same commit that changes its rows or ends the run, also after the run has ended, and counts something new for a reader who scrolled up only when a step is added or its text, result, payload or failure changes (2026-12-25). Another trial shown in the same view does not count as having run there, and starts with no new steps counted. A streamed run stays one run while its id changes, because its rows carry the stream's reference (`Transcript.continues`) both while the page streams it and after: the stream's last frame, and then the stored trial, give the stored id.
- **Transcript when the run ends** (2026-12-25): a page that was streaming a run keeps the stream's steps for that run's stored trial while it stays open (`useKeptStream` in `web/src/data/hooks.ts`), on the task page and the trial page. Once the stored row is read the header comes from it, and until then the stream's header shows without cost, failure or final answer, so cost, failure and the `finalAnswer` field are never the stream's (`overStoredRow`). A row that reads queued or running is read again on the trial's live event, on both pages, so a finished run does not stay running. The stored row carries no final answer and no steps, so while the stream's steps stand in, a final answer on screen is the one among those steps. The stored trial is taken to be the stream's when it has the stream's own id, as on the trial page, or is the trial the stream named. A stream that named none is kept for a trial only when its reference is of the page's job and the stored row's job and name (on a two-VM lane, the pushed agent name) spell it. While that row is still being read, the trial is taken to be the stream's unless the page's job lists more than one trial, and a read that fails before the row ever matched ends that. One window is left: once one of two trials is stored, the job's read no longer asks a batch lane's bucket for live streams, so it can list that one trial alone, and the other's steps can show under it for the length of that one row read. The steps are forgotten when the row read is refused (401, 403 or 404) or the viewer changes, and are not shown while the page may not stream (its task read is missing or refused, or the task names a log). After the run's end only the stream's steps are used, not its loading state or its errors. While it has sent no step, the stored steps show. The steps it has sent stand in for the stored ones: the page makes no prepared read for that trial and offers no more to load. The exception is a stream that ended without the whole trajectory, or lost its connection: its steps give way to the stored ones as soon as a stored step has loaded, and until then the stored read's loading line or error shows under them. A reload keeps nothing.
- **The strip**: status, lane, phase, parser tier, model, agent, wall time, tokens (including `thinking` when `TrialDetail.n_reasoning_tokens` or ATIF `extra` reports it, omitted when absent — never fabricated as zero; per-turn token counts also render on rows when reported) and cost (the running figure, shown bare with no `estimated` word) from data the stream and the job already carry; an error strip appears only when the trial carries an `attempt_failure` or the job a terminal error. A failure whose text says the task's own reference solution failed also states the task-defect meaning beside the code (`referenceFailureMeaning` in `web/src/data/failure-reasons.ts`). The strip and the rows read `extra` through `web/src/lib/atif.ts`, which uses the same paths as the server's `STEP_TOKEN_EXTRAS` and `FINAL_TOKEN_EXTRAS` (`test_metric_registry.py` fails when the two lists differ). A turn that reports only thinking shows only its thinking count, with no input or output shown as zero, and a reported zero shows as `0 thinking` on its row. For every lane and harness the strip's thinking total is hidden unless it is whole: `n_reasoning_tokens` is null unless every source trajectory was read and the trace sealed a total or every agent turn reported a count (`covered == eligible`), the same rule the browser applies. A running trial's live preview shows no thinking total until the trial finishes, and its rows keep their per-turn counts. A count or sum past `Number.MAX_SAFE_INTEGER` is left out rather than shown rounded: `trialWireSchema` passes the trial's input, cache, output and thinking counts through `atif.ts`'s `tokenCount`, and ATIF counts go through the same check. A combined playback also needs every source trajectory read (`_ge_retained_metrics`), and a prepared trajectory needs no pages left to load.
- **Live cost** (STA-1951). On local and GCP Batch runs, a structured Harbor preview carries earlier sessions' costs across context clears. When the projector cannot price the committed usage, the publisher sends a null estimate. A replacement log can restore the estimate when it names the model of an earlier call ([worker loop](../runbooks/worker-loop.md)).
- **Live token totals**. On both lanes, the publisher sends a null token total if a Claude Code or Grok Build session reports a cost without a token count. See [worker loop](../runbooks/worker-loop.md) for late counts.
- **Time on steps**: the worker's tail stamps arrival time on steps whose log carried none, so each row shows how long it took.
- **Live log tab** (2026-12-24, [ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md)): the task page of a task that names a log (`live_log` in the workspace read) has a `Live log` tab beside its runs' other tabs. The page opens on it, while the run is live and after it has ended, also on a reload; the tab is then named `Combined log` (2026-12-25, STA-1624). A run whose log ended without a line (`onEmpty`) opens on Logs when it failed, else on Transcript. `LiveLog` (`web/src/components/live-log.tsx`) joins the messages of the stream's `agent` steps, so the opening request and the grader's output are not in it, and draws the text whole in blocks of 100 entries, masked by `redactSecrets` as a transcript is. The browser skips the layout of the blocks out of view, except the last two (`content-visibility`, 2026-12-26); their text stays in the page, so the browser's own search finds it. It streams `/trials/{id}/stream` only while the tab is open (2026-12-25, STA-1587): leaving the tab ends the request, and opening it again reads from the first line. For such a task the page opens no stream of its own (`useWorkspace` waits for the task read, then streams only when the task names no log). When the run ends, an open tab keeps the stream it opened on the live reference, with its text and the reader's place (2026-12-25): `LiveLog` opens anew, with every source shown, only for another live reference, or for the stored trial when its own stream was lost. A failed run moves a reader to Logs from every tab except this one, and from this one too when its log has no line yet (`reopenKey` and `staysOpen` of `ModuleHost`). A tab opened after the end reads the stored file, as [What a team run shows](#what-a-team-run-shows-and-the-file-each-view-reads) says. When that file list names no log, the tab replays the stored trial's stream, where a final trajectory never replaces the log's steps. When the list cannot be read, the tab shows the error and `Retry`, and replays nothing (2026-12-26). An ended regrade (`retry_of_trial_id` of the job read) has the tab when its file list names a log, whatever its own version names, because the log is the graded run's; it also has the tab when that list cannot be read. It has one button for each source it finds. A log opened while its run is live stays at the newest line, also past the end, until the reader scrolls up; an ended log opens at its start. A paused or lost stream shows its reason above the text. The page's `Cancel` button also stands beside the log, for whoever may cancel the run. From the press until the run ends, `CancelRequested` stands in its place with the job's `cancel_requested_at` (2026-12-30, STA-1582), as on the draft page and in the Runs list. Until the trial is stored, on every lane, Transcript says that the run's data is not there yet, with the job's error when it has one, and the tab bar leaves out the agent and model, which only that stream names; then Transcript shows the recorded trajectory. Not covered: the draft page, which shows no live transcript of any run.
- **Team summary** (STA-1738). On the task and trial pages, a stream that finishes without a root trajectory labels its fallback **Team summary** when the stream or recorded agent is `team-harness` or the trial has stored members. The notice identifies the live preview or recorded transcript. A stored team with an empty summary omits “No steps recorded for this trial.” The task page labels its buttons **Agent transcripts**. Both pages highlight the selected agent. Single-agent notices and errors reading individual files stay visible on every lane.
- **A team's transcripts** (2026-12-25, STA-1588, [ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#reading-what-each-agent-did)): on the task page, the Transcript tab of a stored team run has a button for each agent's transcript under the run's totals, and the chosen agent's transcript under the buttons (`TeamTranscripts`, `web/src/components/team-transcripts.tsx`). The page takes a run for a team's when the trial has stored seats (`TrialDetail.team_members`) or its agent is `team-harness`, since an imported regrade stores no seats. `seatTraces` puts the buttons in order: by the step's name, as the API orders a multi-step run's files, then names with no number at the end, as a lead's, then the rest by number. It takes `trajectory.json` and the ATIF v2 names `trajectory.atif.jsonl`, `trajectory.atif-e.jsonl` and `trajectory.atif.tar.zst`, and gives an agent with several of them in a step one button, for the first in that order (STA-2176). Of these names the API lists only `trajectory.json` (`is_seat_trace`), and the transcript viewer does not read v2 records yet. On the task page the first is open from the start, and the chosen one has `aria-pressed`; on the trial page (`autoSelect={false}`) no agent opens until chosen, with the selection keyed to the trial and viewer so no seat transcript or download loads on page open. The names come from `GET /trials/{id}/artifacts?outputs=false`, so the buttons do not wait for an output archive to be read (2026-12-25, STA-1602). The Outputs tab reads the full list when it opens; both cache entries sit under `tracesQueryKey`, so the re-read when a job ends covers both. The trial page makes both reads: its Traces list and `Download trajectory` use the one without outputs, and its outputs section and output links the full one, with its own loading line, error and Retry (`OutputsReadPending`, `OutputsReadError`). Only the chosen transcript is read (`TraceBody`, which the trial page's Traces list uses as well), and `download` beside the buttons saves it once chosen. The trial page shows the same component under `transcripts` (2026-12-25, STA-1624), so its Traces list leaves the seats' files out. `TeamTranscripts` reads nothing while another tab is open, because `ModuleHost` draws its `below` content with the open tab only. On a finished team run, the task page itself asks for that list without outputs whatever the tab, as the same query, and holds Retry grading's slower trial read until the list has answered or failed (2026-12-25, STA-1602); a failed run does so only when it opens on its log (STA-1624), since Logs needs no list. A transcript that cannot be read shows its error in its place, and the other buttons still work; a list that cannot be read shows the error and Retry. An agent with no stored transcript has no button. This holds on every lane and for an imported run. An import whose `result.json` names another agent than `team-harness` still stores seats and gets buttons when `result.json` declares explicit team seats (`task_history.py`, `_is_team_payload`), and takes its plan from the [matched version](../adrs/adr-0076-private-job-history.md). An import that neither names `team-harness` nor declares explicit team seats has no buttons, stores no seats and lists no seat files. A run with one agent, with steps or without, shows its one transcript and no buttons. Not covered: the draft page, which shows no transcript of any run.
- **Logs tab**: `GET /jobs/{id}/logs` is re-read when a live event says the job's row changed or, on GCP Batch, that its log was written, or when the reader presses Refresh logs. A log marked `streaming` shows a pulse, and a running job's log stays at its newest line until the reader scrolls up. A failed re-read keeps the text already shown. A terminal job's retained log is read once, and the text already on screen stays for the same viewer and job while that read is out (2026-12-25); if that read fails, the error takes its place. A batch lane answers `agent: pending` until the VM has pushed its first tail to the bucket, which is where the API reads it.

Workspace transcripts, grades, retained metrics, trial-to-task links and grading
retry controls share one trial-detail query keyed by trial and viewer identity.
The retained verifier uses that same detail on the trial page and the task page,
while its rewards and report reads still refresh independently.
A successful, completely graded regrade still supplies the original trial's grading; the shared
original detail selects that regrade, whose retained evidence is read separately.
Another judge's grading (`grading_purpose = "additional"`, 2026-10-23) is never selected
there. Under the verdict the trial page shows "Gradings of this run" (`TrialGradings`,
`GET /trials/{id}/gradings` through `fetchTrialGradings`) once a run has more than one
grading: one row per grading, the counted one first and marked `counted`, with its judge,
kind (launch judge, regrade, another judge), reward, criteria passed and job status, each
other grading linking to its own trial page. A run graded once shows no list.
The submitter of an imported trial also reads `TrialDetail.imported` (`TrialImportedRead`).
The header shows points when `earned` and `available` are both recorded, and a label chip when
`import_label` returns one: the first that applies of `control`, `partial`, `regrade` and
`ungraded` (a succeeded run with no earned points). Any other import has no chip, so a partial
regrade reads `partial` and an ungraded regrade reads `regrade`. When `source_trial_id` is set,
the header links to `/trials/<source_trial_id>` whether or not a verdict was recorded.
Once the traces read succeeds, each roster seat with no `agent/<seat>/trajectory.json`, nor
one of its ATIF v2 names (`seatOfTrace`), in the list, for the trial or under any `steps/<step>/`, reads "trace missing". The API lists seat files for `team-harness` trials. A 404 on that
read counts as an empty list, so every roster seat reads "trace missing"; any other failed read
marks none, and an import with no roster adds no such rows. On every lane, a failed first read shows
"Failed to load traces", the error and Retry in place of the empty-list line; a failed re-read of a
list already shown keeps it, except a 403, which drops the list and shows the error. `imported` is null for a hosted
trial and for a viewer who fails `viewer_owns`, another admin included, because the importer
stores every import `owner_only`.
A `team-harness` trial also has a Team table above Traces (`TrialTeamMembers`), one row per
stored `TrialDetail.team_members` seat, on every lane and for every reader of the trial. The
table is absent when that list is empty: before the trial's results are stored, for an imported
regrade, and for stored results that name no seats of a job with no plan. `lifecycle_status` shows as the API sends it.
The API sends `startup_error` only to a viewer who passes `viewer_owns`. A seat's effort is `observed_reasoning`,
else `planned_reasoning`, and reads `high (planned xhigh)` when both are known and differ (STA-1591). `assignment_count` is
headed "Messages received", because team-harness reports no count of assignments and ingest counts
the direct messages addressed to the seat. `seatCostLabel` shows a dash for a cost with unpriced
calls beside it, whatever the priced part is, since that is not the seat's cost (STA-1592). A null
value also shows a dash. Score comes from Zero alone
([who may read it](zero-display-sync.md#trial-seat-score-storage)): two decimals, so a zero reads `0.00`; a `not used`
chip for a seat that did no work; else a dash labelled Ungraded, or Unavailable while no stored part lists the
seat. A `conflict` chip sits beside `not used` or the dash when the grader disagrees with the run, with no number.
A trial with steps keeps one row per seat, merged as
[run outcomes](run-outcome-classification.md#hosted-team-harness-evidence-rubric-revisions-and-withheld-grades)
says, and the transcript buttons have `steps/<step>/agent/<seat>/trajectory.json` once per step and seat.
Since STA-1568 (2026-12-24) `TrialTeam` wraps that table. Under a seat's State it shows the error
`harbor_payload` records for it (`readRunEnding`), and under an `errored` seat's row the files directly in
`agent/<seat>/` or `steps/<step>/agent/<seat>/`, except `trajectory.json`. The files come from one listing of every
run-folder file, of the agent-phase folder when `agentPhaseFolder` is set, read only when a seat is `errored` and
only where `shouldOfferRunFolder` holds. A listing the server cut adds Not every file in the run folder is listed. When a
phase folder's listing answers 404, Team says This trial's agent phase folder is
unavailable in storage; with no phase it says nothing, as `RunFolder` does. The hub's `agent/hub/messages.json` stays in the run folder; no view lists its raw messages (STA-1624). The
transcript's `run ended` line shows `team.ended`, the trial's `exception_type` and
`exception_info.exception_message`, in the warning color unless no type or message is recorded
and `team.ended` is absent or ends ` finished`; the two payload fields and the seat errors arrive only for a viewer who
passes `viewer_owns`, the exception type for every reader. A `team-harness` run with no recorded model names
none, on the trial page and in runs lists (`modelOrFallback`), and its transcript does not say
No steps recorded.
An original import's seats come from `result.json` and from the trial's
`agent/hub/{lifecycle,usage,messages}.json` and seat trajectories, read by hosted ingest's parser
(`task_history._team_evidence`). A file over `MAX_INGEST_JSON_BYTES` is skipped, and `result.json`
alone names the seats when those files hold no team evidence. Importing the same files again fills
the stored seat rows (`task_history._fill_team_seats`) and sets the token totals of the trial and its run
(`task_history._fill_team_totals`, STA-1592), unless the run was deleted.
[ADR-0076](../adrs/adr-0076-private-job-history.md) says which values that replaces.
When a workbench source job becomes terminal, its existing refresh also invalidates
that viewer's detail so cached partial grading metadata cannot survive the refresh.
Finished detail stays fresh for 30 seconds; unfinished detail stays immediately
stale, so each live-event refetch reads the current row. The cached detail omits the
Harbor payload; when it contains an embedded trajectory, playback reads the raw
detail separately without caching that document. Starting a grading retry cancels
pending detail reads and refreshes only detail and retry state. Completion cancels
pending detail reads and invalidates every trial query.
The trial and workbench render the grading replacement's status as an action
when its exact task version is readable. Selection rechecks the replacement's
job detail before opening its workbench. A withheld or unresolved target is text.
Published-task, draft and trial workspaces use the same data hook.

Retained run, trial, transcript and trajectory views label token subtotals and cost
estimates with their trajectory coverage. The API retains the pricing basis,
including frozen or current advertised catalog rates; missing cost never renders
as zero. The task page's Runs section preserves these labels, and its
known-cost summary marks missing runs as partial. A job cost is used only when
its recorded scope or retained coverage establishes authority; a placeholder zero
cannot replace a known partial estimate. Retained playback names each
source trajectory and excludes cross-source timestamps from duration and stall
calculations, so parallel steps do not imply one sequential execution.
Trajectory timestamp extrema use reductions, so retained files with many timed
steps remain renderable without exceeding JavaScript's function argument limit.
When root and step trajectories coexist, `agent/root-trajectory.json` exposes the
original root alongside the combined playback. Each artifact catalog enumerates
agent trajectories once per request. Local and stored step inventories stop before
allocating or sorting an oversized set; overflow stays unknown. Finished step
playback takes precedence over an incomplete `.ge-live` root snapshot.
Combined playback budgets repeated source labels and call IDs before allocating
rewritten steps, then enforces the 64 MiB encoded-document limit. Oversized
combined aliases are unavailable; individual step artifacts remain downloadable.
File-backed trajectory downloads, including direct step and original-root paths, scrub
complete JSON values before serialization, preserving credential and sensitive-key
context across output chunks. They stream token by token (`_scrubbed_json_file_chunks`),
holding one value at a time. When saved redaction context includes a composite-length
credential, a pre-scan reads direct tool-parameter schema roots for an unambiguous
`$schema` dialect before the second streaming pass. Without those spans, the reader
streams in one pass. No temporary file is used. The existing source-size limit remains
in force, and downloads take no slot. A trace artifact
(`GET /trials/{id}/artifacts/{name}`) is scrubbed on both local and stored-artifact
lanes and returns at most its last 4 MiB with `truncated` set, so no request holds a whole
file; `fetchTrialTrace` then reads an agent transcript or trajectory whole from the
streaming `/download` route, so every view shows it uncut. A retained task
output keeps its 4 MiB head as a preview. The terminal stream event carries the whole
trajectory. Before parsing,
retained combination caps containers and member separators at 100,000 across
all sources and nesting at 64 levels. Retained trajectory metrics
(`trace_metrics.extract_async`), prepared playback (`trial_display.save_trial_display`),
raw `agent/trajectory.json` previews and downloads (`routers/trials.py`), final stream
reads (`trial_stream.relay_final_trajectory`) and trial-analysis source reads
(`trial_analysis.prepare_trial_analysis`) share `PROJECTION_SLOTS` (two per process) and
wait for a slot instead of returning unavailable when busy (`STA-1583`). Encoded observations consume the
same structural budget before nested parsing. A direct download ends mid-stream
when its JSON is malformed or has data after the document, when it nests deeper
than 9,000 levels (`MAX_JSON_DEPTH`, under the about 10,000 `json.loads` read before
streaming), when it is not valid UTF-8, or when its local file changed while it was read; a text trace instead serves
the bytes it held when opened, since an appended log's head is still true. The
fold's shape check refuses the same files, and reads a repeated key's last value as
`json.loads` does. Every download closes its file and the trial's bucket client
however the body ends, client disconnect included. Safe individual steps remain available when only their
combined projection exceeds its limits. JSON whitespace can change on download.
Two separate process-wide download slots, for the combined multi-step download only,
remain held from before parsing until the trajectory iterator closes. That combined download alone has a 60-second response deadline (a direct one streams to the end),
including blocked sends; completion, disconnect and timeout release the document
and bucket client. Closing waits for an in-flight chunk before releasing its slot.
The shared client contract preserves cached-token subtotals and their coverage.
Custom benchmark rounds accept legacy token totals only with complete task
coverage; otherwise the retained subtotal reads “<n> · partial”, with no coverage count. Aggregate
job-cost scope requires every constituent cost to be authoritative. Transcript
headers use the same input/output subtotal labels, without coverage counts.
Recorded job cost is labeled as an aggregate; it takes precedence over a competing
estimate while missing token coverage remains partial. Superseded run rows retain
execution usage without restoring their grades. Currency from complete recorded
receipts stays separate from missing token inventory; another unpriced execution
keeps the group's known money subtotal partial.

Completed-run tables show input, output, cached input, and input-plus-output totals
from the run response, with an expandable breakdown and no per-trajectory fetches.
Each category keeps its own coverage; cached input and reasoning tokens are not added twice.
Shared token labels use fixed en-US formatting so server and browser locale defaults agree.
Run elapsed measures job start to completion, including setup, waits, and grading;
queue time is submission to job start. Durations past a minute read `m:ss`, and past an
hour `h:mm:ss` with hours counting on past a day (`formatDuration`, shared by run groups,
benchmark rounds and cards, dataset imports,
observability and the trajectory viewer); missing or reversed timestamps remain unknown
rather than becoming zero.

### What a team run shows, and the file each view reads

The combined log is the text that scrolls on the task page while a team works. This is the one place that
says what is shown of a team run, when, and from which file of the trial's folder (2026-12-25,
[STA-1624](https://linear.app/standard-environments/issue/STA-1624)). It holds for every lane and team.

| View | While the run is live | After it has ended | File |
|---|---|---|---|
| Combined log, for a task version that names one with `live_log` | Task page, `Live log` tab, from the trial's stream | Task page, `Combined log` tab; trial page, `combined log` | The named file, such as `live/combined.log` or `agent/team.log` |
| Each agent's transcript | Not shown | Task page, `Transcript` tab; trial page, `transcripts` (`TeamTranscripts`) | `agent/<seat>/trajectory.json` or `steps/<step>/agent/<seat>/trajectory.json` |
| The seats, their tokens and cost | Not shown | Trial page, `Team` | None: the stored seat rows (`TrialDetail.team_members`) |
| The agents' messages to each other | In the log, when the task writes them there | In the log likewise; `Team` counts each seat's as Messages received | `agent/hub/messages.json`, in the run folder; no view lists its messages |
| A failed seat's other files | Not shown | Trial page, under an `errored` seat in `Team` | `agent/<seat>/` |

After the end both pages read the log through `StoredLog` (`web/src/components/live-log.tsx`), with the same source
buttons as the live view, and a download. A log that one JSON read returns whole shows from its first line. A larger
one opens with the last 4 MiB that the read returns (`truncated`), says so, and `Show the whole log` reads all of it
through the download route, only on that click, and opens at its first line (2026-12-26). The file is the `task-log` row of
`GET /trials/{id}/artifacts?outputs=false&task_log=true`. `trial_task_log`
(`services/api/src/ge_api/services/trial_artifacts.py`) takes its name from the `task.toml` of the version the trial
ran, never a fixed name, and returns none for an imported trial whose version is unknown
(`imported_runs.run_version`), even when filed under a newer task version. It takes the place of an `agent-transcript` row of the same name; a file already listed
as another kind keeps that kind and is not shown as the log. A version that names no log, a file that was not
stored, one with no text and one over `MAX_SOURCE_BYTES` (512 MiB, for every trace) show no log, and no empty box
on the trial page. A regrade shows the log of the
run it graded when the reader passes `job_logs_readable_to` and `trial_evidence_allowed` for both runs on the exact `(job_id, trial_id)` pair (`_readable_log_trial`, `_log_trial`), since a grader's run stores none: manual retries walk `retry_of_trial_id`, while automatic grading retries (and non-cyclic manual retries atop them whose `source_agent_job_id` matches the root for scrubbing and whose provenance agrees) resolve a persisted source `Trial` only via `proven_source_identity` (`_proven_log_trial`), never from retry `external_ref` alone or the grader tree. A run graded on a
machine of its own ships two trees, and its log is read from the agent phase's (`resolve_trial_artifacts`). Whoever may read
the run's logs (`job_logs_readable_to` and `trial_evidence_allowed`, never campaign-board or public-task trace visibility grants) may read
its log, masked by the run's credentials as every trace is; the rest of the run folder keeps its own
rule. Without `task_log=true` no route names the log, so other readers of the list are unchanged.

Not covered: a log inside a step's folder, for a task with `[[steps]]`; a team run whose version named no log, which
shows its agents' transcripts only; and an automatic grading retry without a verified persisted source `Trial` row
(absent, unknown, failed, or multi-trial provenance, or a no-trial source job).

### 5. The task page and its bundle files

`/tasks/{id}` is the one page for a published task version, for its owner and for
anyone who can read it. Its left pane, Task definition, is one scrolling column of
sections, with no tabs: Instruction (the instruction editor, plus task suggestions
where they apply), Criteria (the layout's `criteria` slot),
Environment (runtime profile, MCP servers, bundle download), Files, Runs, and Gate
checks (the nop and oracle rungs, then the Harbor Analyze report). The header shows
the title, version, domain and category beside the name, a fork's "behind origin vN → vM" chip
when its origin has a newer accepted version the viewer may open, and an "Update fork" button
on every fork. The button opens a preview for the fork's owner with write access and is disabled
for other viewers. The header also has Harbor checks and its report
card (see "Harbor checks" below); like the draft and bench pages' headers, it wraps onto more rows when
narrow (the docs panel open) rather than scrolling sideways, so those buttons stay in view. Instruction shows a collapsed Task metadata row when the task has tags.
Expanding it lists the tags, including importer markers. Instruction and criteria are read-only on this page for every viewer: its preview
workspace would keep edits only in the browser, so editing goes through Edit to a draft. The sections come from `components/task-sections`, the
former inspector's views, and read the same `GET /tasks/{id}/workspace` response the
page already loads; its gate row also supplies the rung rewards and canary. Files
and Runs read nothing until they scroll within 100px of the pane's bottom edge, and
the Runs section is the page's only run-list read. `?view=<section>` opens the page
scrolled to that section and `?file=<path>` opens Files with that file previewed;
the old `/tasks/{id}/inspect` route redirects there. The bundle download links to the authenticated `GET /tasks/{id}/archive` response
through the web bridge, which streams a `.tar.gz` for that task version. A viewer whose read says
`can_run: false` sees every section, with Run disabled on every lane.

On a private or owner-published fork, the version's owner (with write capability)
sees a status and **Publish fork** or **Unpublish fork** in the header. The action
waits for the server and refreshes the workspace and task lists on success. A
refusal appears beside the control. [Publication](../adrs/adr-0065-private-forks.md)
lets signed-in users read this version and writers copy it. Running the version
still requires execution rights.

Each section heads itself with a plain label and its counts (for example
`Files · 420 files · 85 MB`), and the sections reflow by their own width, so the
draggable split between the definition and run panes (`components/pane-resizer.tsx`,
saved per browser; the trial page has the same split) re-lays them out.

The Runs section reads each run's outcome from `reward` on `GET /trials?task_id=`
(before 2026-10-22 it read a `rewards` field that list never sends, so every run
showed a dash). Since 2026-11-30 (STA-114) it asks with `all_versions=true`, so the list is one
history across every version of the task, newest `startedAt` first with unstarted runs last.
<!-- Review finding declined (PR 3053 r6): dated, ticket-cited notes are this note's convention
on main; the "timeless language" line is a plugin checklist, not a repo rule. -->
The section reads successive trial pages of up to 50 until it has the full visible history.
Pages overlap by one row when the page size allows it. The version history loads alongside the
trials. A mismatched boundary ID restarts the read once immediately. A second mismatch fails
the load. A changed total or an unexpected duplicate uses the shared query client's single
retry. An HTTP 403 displays
**Runs unavailable** immediately. The error view offers **Try again** to reload the history.
Since STA-1539 the section is read again as a run of the task's family finishes or is regraded,
so its row fills in with no reload (`useLiveTaskRuns`). A Harbor check of the shown version already
arrived through the header's card (`useHarborChecks`); gate runs do not (`okf/architectures/live-events.md`).
The count, mean duration and total cost cover the API and bundled corpus rows together.
API rows take their `v<N>` chip from `task_version`. The paged `fetchTaskRuns` overload for sharing
reads one exact task version.
Bundled corpus trials join by task ID and use the digest only for rows without an ID. The existing
`GET /tasks/{org}/{name}/versions` read includes readable versions with zero API trials. For a
version named only by a trial, the page verifies visibility with `GET /tasks/{task_id}` before
adding bundled runs. A 403 or 404 omits that version's bundled rows. A detail read that rejects
cancels its pending siblings before the query reports the error. A visible trial's family
version labels matching corpus rows, including returned forks. The readable task version
supplies the fallback label. This Runs visibility rule applies across Docker, GKE, and
GCP Batch and to bundled rows with no recorded lane. A run the platform failed before grading (`attempt_outcome: failed`)
reads **Failed**, not a dash, and its Error cell names the `attempt_failure` code
with the message in the tooltip; every lane and harness is shown the same way. The
table scrolls sideways when it is wider than the pane. One observer mounts each row's
analysis controls within 100 px of the pane's scroll edge. Its trace link stays available
while they load. Since 2026-12-23 (STA-1495) `GET /trials` names each run's `job_status`,
only for a viewer who may read the job, and on `can_analyze` rows `analysis_running` (of the newest attempt, the one the row reads), so a
row the list calls ended and idle reads neither its job nor its trial analysis on its own.
A row reads its job only for a viewer who may launch and while the list does not call it
ended, and follows that job's events until it ends. It reads its trial analysis only when the
list does not call it idle, or once its panel or a linked report is opened. An analysis
started elsewhere after the list loaded leaves the button reading Analyze, and that click
returns the running attempt. The list also answers `analysis_history_readable` by running the
history read's own rule (`readable_history_jobs`) once for the page: a row told false sends no
GE analyze history read, and the other rows share one batched read. Access granted after the
list loaded counts from the list's next read. A linked Harbor report scrolls the analysis panel
into view when the report renders. Each row offers GE analyze on the run's job and, where `can_analyze` allows,
Harbor's Analyze, whose report opens under the table. On every lane, the run pane's
**Outputs** tab lists the retained outputs the artifacts endpoint names for the viewer,
including on shared runs, and marks one it cannot serve `no download here`. It opens the run folder only when the selected retained trial's
existing detail read succeeds with `redacted: false` for that viewer.
`trial_artifacts.owned_run_folder_trial` admits the trial's submitter and admins, with
private skill evidence reserved for the submitter. A pending,
failed or missing authorization in the detail leaves the artifact listing independent (STA-876).
For regrades where `shouldOfferAgentPhaseFolder` (`components/run-folder.tsx`) holds for that
trial, the **agent phase folder** (`phase="agent"`) appears below it (#2281; the draft
workbench `/tasks/drafts/{id}` has no Outputs tab or run folder). When the
`phase="agent"` listing returns 404 (stored agent tree missing), `fetchTrialFiles` marks the
listing `unavailable` and `RunFolder` shows an unavailable-in-storage alert instead of an empty
folder.

The Files section shows the bundle in the harness library's source browser
(`components/source-browser.tsx`): path search, a paged tree, and a line-numbered
preview with Copy and the open file's manifest mode and digest, opening on `instruction.md`. A `?file=` with no `?view=` still
opens Files. Its Raw / download button saves the whole file the page already read,
so a file past the viewer's 10,000-character preview stays readable in full. Selecting a file authorizes through the visible task, resolves the path
against its immutable layer manifest, and reads only that file's content-addressed
GCS object. The API caps previews at 2 MiB, verifies size and SHA-256, and accepts
UTF-8 text only; directories, binary files, missing blobs, and corrupt content
return explicit failures. No bucket listing or bundle materialization participates.
The tree and preview share the theme's panel fill. Compact tree rows have no
divider between entries and keep a divider under the header.
Both task tree and file routes copy the authorized immutable manifest digest, then
close their read-only request session before storage reads or decoder admission.
Queued decodes therefore hold no database checkout. Shared service callers retain
ownership of their transactions. The routes compose the authorization and manifest
helpers directly; unused task-tree and task-file service wrappers were removed.
The manifest itself is read with `get_prefix` one byte past `MAX_MANIFEST_BYTES`, so an
oversized object (a legacy tarball digest included) is refused without being
transferred whole (SN-U4); the store needs no whole-object read for any of it.

The shared manifest reader can authorize several visible tasks in one query and
admit unique manifests in batches of at most eight. Eight shared fetch/decode
pipeline slots per API event loop permit parallel storage I/O; a separate decoder
slot serializes decoding. Up to eight raw buffers may be retained; later callers
wait before fetching. Cancellation drains queued or active decoding before releasing
pipeline slots. Separate loops/processes have separate slots. This scheduling bound
does not cap entries retained in a caller's cache. Prompt listing callers scope
full-input caches to one eight-member batch or one draft comparison, releasing
entries and configuration bytes before the next work unit. The task page's Files
section keeps its existing per-manifest limit. Neither reader adds an aggregate workload cap.
Prompt configuration reads verify content-addressed bytes, and cancellation drains
active reads and decoder threads. Complete response metadata still grows with selection.

A trial whose `.ge-live` control files exist only in a stored tree replays from them
the same way (SN-U7): each file is read under `LIVE_CONTROL_CAPS` through the
verifying reader, and `live_trajectory.parse_authoritative`, `parse_step_records` and
`steps_of` parse those bytes, so the stream and the artifact routes never materialise
a directory to read a run's steps.


### 6. Forks and custom benchmarks (2026-09-30)

Fork moved from My tasks to the benchmark tasks table: each row has Fork, and
"Fork selected (n)" sits with the selection controls. Both open one dialog that
forks only, adds to one of the caller's benchmarks, or creates one with a
prefilled taxonomy form (`okf/datasets/custom-benchmarks.md`). My tasks no longer
forks; it lists the caller's forks by lineage (`forked=true`), whatever their
visibility, and a failed forks load shows a Retry.

Dataset benchmark task pages, taxonomy filters and membership counts fetch only while Tasks is visible.
Public and custom benchmark task pages share the 50, 100, 200 and 500 per-page control;
their defaults remain 50 and 100 respectively, and changing size returns to the first page.
On both dataset and custom benchmarks, hidden task histories pause the batch read and its live re-reads,
older-page refresh and continuation loading. Returning to Tasks resumes reads while
retaining selection, launch settings, expanded rows and any unsaved custom task order.
When browser history remounts either benchmark page, its first tab follows the restored URL.
The first commit starts the reads for that view.

Standard and Model groups on custom benchmarks and datasets use the same workflow controls. A team
row uses its stored lineup label and opens a roster beside the model cell. The roster lists the
seats' roles, labels, models, reasoning and harness versions. A mixed board exposes counts for All,
Single, Teams and any Unresolved evidence. When unresolved rows coexist with known single-agent
rows, the controls also offer Single. Declared multi-step workflows are shown as a capability.
The toolbar shows Step when the workflow lists steps or the link requests one.
A selected step adds its score column when the descriptor includes it. If the results
list omits the requested step, Step shows Overall and subsequent reads apply the same
score range to the overall score. The address keeps the step so another comparison
or a later result can restore it. After this switch, Clear step removes the step from
the address. Both Clear step and choosing Overall preserve the other filters and grouping.
A filtered Custom Standard page with zero ranked matches names completed configurations,
and matching in-progress configurations still appear below it. Group by operates on loaded rows,
keeps their original ranks, and uses the same available fields in the selector and table. Team boards
include seat and label groupings, while multi-step or unresolved boards without teams offer Score band.
Group counts use the stored lineup label or, for unlabeled teams, the launcher and configured
seats. Library Standard fits four data rows plus their preceding group headings and names the round
beside an incomplete team's roster. Saved Standard and Model groups remain selectable.

The workflow query parameters travel across benchmark tabs. Changing a filter starts the scores at
the first page. Model groups also returns to the first page when its owner or setup changes. A
Standard comparison's REST placeholder retains scores while paging or sorting
within the same comparison, partition, revision, filters and freshness boundary, subject to access
refusals. Active filters and grouping can be cleared while Standard reports Building or when the
comparison lacks their controls. The editor preserves shared alternatives and the remaining draft
values when any one of several seat predicates is removed.
Shared links ignore empty seat predicates, reject predicate lists that exceed the REST limits,
discard unsupported grouping names, and omit step names the read cannot encode. The Library
Standard completion action holds the current
filters until release, then applies any change from a shared link or browser history.
Changing viewers or losing access to a leaderboard clears the workflow selection. A custom benchmark
detail refusal (401, 403 or 404) clears it even before the Leaderboard mounts and keeps the selected
tab and comparison in the address. A new Zero withdrawal clears it when no replacement page
is visible. Custom Standard and both Model groups views keep the selection when Zero disconnects
while REST is pending. A later filter change can read REST under the same withdrawal boundary.
Dataset Standard combines declared modes, roles, label keys, and steps from the groups read with
those observed in its Zero snapshot. When both descriptors are present, the count comes from the snapshot. See
[Leaderboard filters](../datasets/custom-benchmarks.md#leaderboard-filters) for predicate semantics.

Task run history on both benchmark pages fits four measured rows before scrolling.
Matching task versions and recorded configurations aggregate into one row. Details show
each trial score beside View run for singletons or within numbered trial links. The row
menu opens all rounds in another four-row scroll region. Individual job details and deletion remain available inside an aggregate.

The dataset benchmark page and the custom benchmark page render their task rows
through one component, `components/task-set-table.tsx` (`TaskSetTable`); the
Open and Fork actions are its `TaskRowActions`, both on the Action Soft fill, and
Open is the row link itself. The task name and Open both go to `/tasks/{id}`. The dataset page offers Fork to a writer on every row. The custom
page offers Open on every member and Fork only where the viewer can write and the
member read's `can_run` is true, so a View grantee sees no Fork. Each page still loads its
own rows from its own route and owns its selection, cap, launcher and extra
columns (the dataset page's graded-run toggle and metadata columns, the custom
page's `#`, Benchmark, Runs and move/remove controls), so only the rendering is shared. The
checkbox now sits inside the Task cell on both pages; the custom page's separate
checkbox column is gone. A row whose task read carries `run_readiness` with
`runnable: false` shows a "not runnable: <reason>" chip and a disabled checkbox
with the reason as its title, on both pages; the header select-all skips such rows, and a row already selected can still be
unticked. A task read without the field (the API before `run_readiness`) shows
nothing extra. A fork's row whose read carries `fork_origin` with a `latest_version` shows a
"behind origin vN → vM" chip beside its state chip (`ForkOriginChip`, the same chip the task page
header shows; `okf/datasets/custom-benchmarks.md`, Where it shows). One Update control per row
(#1841, third slice): on the Tasks tab of a custom benchmark the reader owns and may edit, the
action is the row menu's "Update fork" and the page passes `updateInRowMenu`, the same
condition that adds the item (`updateInMenu`: `editable`, `canWrite`, and the reader owns it).
Everywhere else (/tasks My tasks and Forks, a curated benchmark's rows, a custom benchmark the
reader cannot edit or edits through a share) the inline "Update fork" button stays outside the row
link on each fork, including current forks and forks with an inaccessible origin. `task-set-table.test.tsx` and
`custom-benchmark-detail.update.test.tsx` cover both cases. The dataset page remembers every blocked task on the pages it has visited: it
withholds "Select entire benchmark" from then on, ends an all-mode selection when
a blocked task turns up, and keeps a blocked pick that is still ticked out of the
launch and out of the subset-cap count. Rows never visited are not visible, so the
launch stays the authority for them.
A placeholder page (the previous query's rows, shown while another identity's or
filter's page loads) adds nothing to that memory. From a launch's start until the
reader's picks next change after it settles, both pages keep the launcher's result
under the launched selection's key (`resultKey`, `lib/held-launch.ts`), so a readiness
refresh mid-launch keeps its result and link; a launch always submits the live,
runnable-only selection. A held result stays shown even when the live picks pass the
500-task cap, and the launcher itself refuses a subset past the cap (a pick that turns
runnable again can take a page there), so neither page can send one.
On the custom page the header toggles over the runnable members only, is disabled
with none and nothing picked, and past the subset cap it only clears, a pick that
turned unrunnable included.

My tasks and Forks render through the same table, with one selection across both
lists and their pages (`selection-run.tsx`). Workspace (`/tasks`, the default landing route) renders inside the persistent `AppShell` left sidebar (`app-sidebar.tsx`, `tasks-sections.ts`, `tasks-surface.tsx`,
[ADR-0132](../adrs/adr-0132-persistent-left-navigation.md), superseding [ADR-0072](../adrs/adr-0072-evaluations-sidebar-navigation.md)) with core sections
(`CORE_TASKS_SECTIONS`): My benchmarks (default,
`benchmarks-pane.tsx`, hosting My benchmarks with conditional Shared with me and My
organization benchmark tabs mirrored in `?tab=`), Tasks (`?section=tasks`, `tasks-pane.tsx`,
hosting Tasks, Drafts, Forks, and conditional teammates' organization tasks), Evals
(`?section=evals`), Eval library (`?section=eval-library`, `eval-library.tsx`, showing the
owner's dated eval tasks with filters), EDD (`?section=edd`, `edd/edd-workspace.tsx`, Paths &
Probes, Seed First, Agent Loop & Briefs, and read-only Board summary over the hosted EDD routes),
Eval planner (`?section=eval-planner`, [App Library, drafts, repository scans, scope editing and conversion views](../adrs/adr-0134-hosted-eval-planner.md)),
Workflows (`?section=workflows`, which shows
`AgentTraces` for every signed-in user), and Refinements (`?section=refinements`, `refinements.tsx`,
also for every signed-in user; `?section=refinement-sessions` redirects there, while the `admin` role's
collected runs moved to Settings → Plugins → Workflow refinement), plus any build-time deployment sections (with optional nested `children` links) appended
from `tasks-extensions.ts` (`EXTRA_TASKS_SECTIONS`) and `tasks-surface-extensions.tsx`
(`EXTRA_TASKS_SECTION_BODY`, verified at module load by `verifyTasksSectionBodies`,
optionally gated by `audience`, and receiving raw `?tab=`). The global sidebar shows no count badges, and `TasksSurface` keeps the
benchmark form state across section switches and renders `SelectionRun` while there are picks.
Only runnable versions can be ticked, at
most the run's subset cap in total; each pick is read from the live rows when they hold
it, so one that turned unrunnable stays ticked, to untick (by its row or its page's header),
but never reaches the run and does not count against the cap. When a blocked pick runs
again beside its replacement the picks can pass the cap; nothing is cut to fit, and
Configure is refused with how many to untick.
"Configure run (n)" reuses a live custom benchmark holding exactly the selected versions
(`POST /custom-benchmarks/match`), or, for an identity that can write, offers to create one named
"Selection <date> (n tasks)" with the taxonomy most common among them, editable
before create. The create sends the versions with the benchmark's fields in one request
(`POST /custom-benchmarks` with `tasks`), which makes it holding them in selection order
or makes nothing, and the run launcher opens on that benchmark. The launch submits the picked versions
by id (a subset), never "all", so a benchmark whose members changed after the match is refused
instead of running other tasks. The match refuses a picked version that can no longer run,
with its reason, which covers a pick on a page the browser no longer lists. The benchmark stays live in My
benchmarks for Run again and Rounds; nothing archives it. A create refusal, a refused
task included, shows under the form and leaves no benchmark, so the form sends again.
While a create or the launcher's submit is in
flight the selection is held: rows, page headers and Clear selection are disabled, the
picked list is frozen, from then until the picks next change, so a refetch cannot remount the
run section under the request or take a settled launch's result off the screen, and the
page's other create forms wait, as the selection (its open launcher
included) waits for them. A failed match ends
with an error rather than a create. Both tables
show Domain, Capability, Updated and, on My tasks with write access, Author, with the
state chip in the Task cell; the old Category, Criteria and Last score columns are
gone (Capability shows the category, and the list API never filled the other two).
Under the Tasks sidebar section (`/tasks?section=tasks`), `TasksPane` (`web/src/app/(app)/tasks/tasks-pane.tsx`)
consolidates Tasks (default), Drafts (`?tab=drafts`), Forks (`?tab=forks`), and conditional
My organization tasks (`?tab=organization`, shown only when teammates in a shared organization
have private tasks) into a `role="tablist"` bar mirrored in the URL via `replaceUrl`. Each
sub-tab uses the full pane height (without the old four-row `FourRowScroll` caps or
`Collapse`/`Expand` toggles): Tasks, Forks, and My organization keep sticky table headers
inside full-height scrolling viewports, Drafts renders an uncapped multi-column card grid,
and Forks and My organization keep their page controls outside the viewport while starting
each offset at the top. Switching away from the Tasks tab unmounts the table and disconnects
its `IntersectionObserver` until the Tasks tab is opened again.
Scrolling near the end of My tasks requests the next 50 task versions and appends
them without replacing loaded rows or selection; My tasks has no paging controls.
The viewport sentinel starts continuation through IntersectionObserver; scroll
events are the fallback when that API is unavailable. Only one request runs at a
time, and an empty page or the reported total ends the list. A failed read keeps
loaded rows and offers Retry tasks; task invalidations refresh every loaded page,
and changing identity starts a separate list and selection.
Author resolves each version's `contributor_id` through `usePersonNames` (Zero's
`people.names`, or `/identity/names` where no replica answers; `zero-display-sync.md`,
Person names) and shows the saved account name and role. The own-list API filters every page to the same
contributor, so appending tasks adds no creator id to the lookup.
An unnamed account shows Unnamed, and a missing creator id or an unfinished or failed name lookup
shows a dash; the task's organization never supplies the author label.

A task's `org/name` reads as the person when its org is an account's user id, the org a fork
lands in when its caller cannot publish in the parent's org (`fork_org`, `okf/architectures/task-orgs.md`). The same names read that names the
Author column also names every org the page shows (Evaluations, Forks and Drafts), one read for the
distinct ids. `OrgSlot` (`components/task-label.tsx`) then draws the saved name, Unnamed when there is
none, in the body font and not the org's mono, so a name someone chose cannot pass for an org slug; a
saved name holding `/` is not drawn, and the raw org shows instead. `TaskLabel` adds the raw `org/name`
on hover and in a copy of the whole label, for the task identity in `task.toml` or `se task init`. An org that is no
account reads as written, and so does every org while the names load or after a failed lookup, so a
personal org's id can show briefly, but once a name is shown it stays while a larger set of ids loads
(`usePersonNames` keeps the previous names and reports `isSuccess` false until the new set arrives). The
same name rule covers every other list that shows a task as `org/name`. The task tables (My tasks,
benchmark and custom benchmark tasks through `TaskSetTable`) and draft cards use `TaskLabel`, so they
also swap the raw `org/name` into a copy of the whole label. The
others carry the raw `org/name` on hover only, since their elements hold more than the label or only
its org: the Runs table and its in-progress list, the graded runs Task column, the fork dialog's result
link and failed list, the launcher's task checklist, the Task QA evidence group's task list, and the
task and draft workbench headers. It does not change aria labels, delete confirmations, search and
filter text, server messages, or a dataset or benchmark identifier, which stay as written.

The Benchmarks index shows only the published catalog, without a private "Mine"
section. Custom collections remain in My tasks; access permissions are unchanged.

In the task workbench, My tasks selection and My Benchmarks, a version whose `task.toml`
names a team fills the Agent section of the ordinary form with its seats (One launcher for
single agents and teams, above). A tag with no team in the stored file keeps the agent picker.
The API reports which fields the command uses without exposing its text.
Each workflow starts with its task defaults. Opening a seat leaves them intact.
The editor is the ordinary card, filled with the seat's harness, model and effort. For a
CLI no harness runs it shows them beside a credential picker, where Change harness
or model opens the catalog and Keep task harness returns without dropping the login.
A seat nobody changed names the key the launch would use, and its effort on that key; in a
version that starts its own agents, the effort its entry names (`named_reasoning`). Each editable row shows the selected credential
label and provider or the applicable default. An unavailable key stays
visible. An empty list of usable keys links to Settings. A replacement opens one
AgentSelector card with the viewer's catalog, model routes and launch options.
Use task default removes just that seat's override. Scripts stay fixed.
Grids remain CLI-only. Changing the selection keeps the picks by seat name.
VM provisioning (Standard or Spot) shows in both forms for any run on a lane whose row takes it.
The published dataset launch form is unchanged.

In Hub, the My benchmarks header shows Create custom benchmark for writers.
The open form stays visible across benchmark tabs. If linking the repository or starting
the import fails after creation, the form shows the error and a link to the benchmark.
Once the caller's task total loads, it appears with any nonzero fork total.
The header stays available while the list loads
or shows a Retry. Build with agent opens `/tasks/build` for writers when
`useChatAccess` reports `shown` ([Benchmark builder](benchmark-builder.md)).
That page hosts `TaskQaWorkspace` with a
`plugin`, which keys its history and last-conversation pointer by plugin; a session
with `evidence` false shows no selection rail, refinement mode or sources. Tasks
uploaded with `se push` appear under Hub → Tasks.
With `--benchmark NAME`, the CLI checks My Benchmarks before uploading. It
requires the exact name of an active, editable private benchmark the caller
owns. After uploads and requested trust receipts succeed, it appends distinct
task IDs and their digests to that benchmark. A failed append leaves completed
uploads in My Tasks. See [ADR-0064](../adrs/adr-0064-cli-benchmark-destination.md).
The usual version updates on save still apply.

A private
version that passed the schema check builds its images on demand with no trust step, and `POST
/tasks/{task_id}/trust` (author only, `se push --trust`) only records local gate scores. Task reads carry `run_readiness`
(run-submission.md), which the task tables render. On the task workbench the owner's current private version (the
workspace's `can_edit`) shows Edit in place of Submit, which opens its successor draft; that draft's
run controls show "Save version" in place of Submit, with no gate or authored-run
precondition, and save the task's next private version. A new-task draft and a fork
draft (no base task) show "Save version" too, and their save mints version 1, private
and the author's (#908); on another user's draft, which an admin may open, Save version is
disabled, since only the author saves. A draft whose base is shared, collaborative or someone else's
shows "Fork to edit": such a task is edited through a fork, which is the
editor's own private copy. Only a draft of a public task (`rfq_submitted`, `benchmark`,
`listed`) keeps Submit, since review is the way to public. Until the base task has
loaded the slot shows a disabled "Checking…", so Submit never flashes on private
work. The saved version is `draft`, and no version of the owner's private task
offers Submit, superseded ones included, since private work is saved, not
reviewed; only the current one offers Edit. The task page offers Submit only on a
reviewable version (`REVIEWED_VISIBILITIES`). On a shared, collaborative or
owner-published version or another user's private version, "Fork to edit"
requires write capability and either `public_fork` visibility or permission to
run the task. The custom benchmark row uses the same rule. That button, also on a draft
whose base is such a task, forks it with the one-step `POST /forks` the benchmark
table's Fork uses, opens a draft on the private copy and goes there; edits not yet
saved in the old draft stay behind. Each task's successful fork is kept while the button
is mounted, so retrying a failed draft open reuses that copy instead of forking again,
and its error shows only on the task it belongs to.

Submit, where it is offered, needs an authored run (`services/authored_runs.py`, refused
in `services/review.py`, on every execution lane): a run by the contributor of that
version or draft revision whose job succeeded, holding a finished trial of its digest
that raised no error and names a model or is a team's (`team-harness`, whose models are
on its seats), at any grade. For a saved version a grading retry or regrade job
(`retry_of_trial_id`) does not count. A `start.sh` run, on `gcpbatch` alone, keeps its
launcher's digest, so it counts by the task its job names once its trial has a seat that
worked: its state is not `unassigned` or `startup_failed` (`NEVER_WORKED`), its CLI is not
`script` and it is not marked as unassigned (`assigned` false); a missing CLI or mark counts
as worked, except for a seat known only from its plan (`recorded_agent`, STA-1591). One that succeeded with no such seat, a `--preflight` for example, is left out.
Otherwise the
header reads running while a run is going, else how the run that ended last did
(cancelled or failed; runs tied for last read cancelled only if all of them were), else not run.

## Gates on a lane-restricted deployment (2026-09-27)

On a deployment whose lane allowlist leaves out the runner's lane (the hosted VM allows only gcpbatch), `POST /tasks/{id}/gate` and `POST /drafts/{id}/gate` answer 409 with the allowlist reason (`lane_refused` for drafts), instead of queuing docker jobs no worker there claims. Harbor checks (2026-11-11), added beside them, picks an allowed lane instead, so it runs there.

## Harbor checks (2026-11-11)

**Harbor checks** in the header of `/tasks/{id}` and `/tasks/drafts/{id}`, and above the fork comparison, runs nop, oracle, `harbor analyze`, `harbor check` and `harbor lint` (every rule) in that order as one validity-gate job on one machine. The press is `POST /tasks/{id}/harbor-checks`, or `POST /drafts/{id}/harbor-checks` with the revision the presser saw. Harbor runs nop and oracle as one job with both agents, one trial at a time, graded in place. The supervisor (`ge_core.harbor_process`) then runs `ge_core.harbor_checks` on the same machine before it writes the exit code, and the report lands in `harbor-checks.json` beside Harbor's `result.json`. Each step records its own error, so a failing nop still gets oracle, analyze, check and lint. Check and lint read a copy of the task taken before Harbor starts, since a trial's service can write into the task's `environment/` through a `${CONTEXT_DIR}` bind. On a task opted into `privileged_environment` the card is only as trustworthy as that task's own services, which control the VM it runs on, its grader included (TM-27's accepted scope in `run-submission.md`). Before it queues, the press admits the version or revision on the deployment's lane as a fresh run is (`sandbox.resolve_sandbox`: the Batch project, region, machine shape and image mappings, frozen into the job's `sandbox_*` columns); a lane refusal is the press's 409 wherever a run of the same version is refused (a generated version without a valid Skill2Env receipt, a source build `_approved_sources` refuses, a non-admin's press on unpublished images), checked last, after the pick, key, options, judge key, env and spend refusals, so a refused press never starts a publish, and an image publish an admin's press starts holds the job (`wait_reason` `image_publish`, `jobs.image_publish_hold`) until it lands. The Workbench guide's Harbor checks section lists every analyze criterion, check criterion and lint rule the run applies.

The card (`GET .../harbor-checks`, one `harbor_check_runs` row per press) has five numbered lines, each pass or fail. A draft's card is read for the `revision_id` the page holds (404 when it names no revision of that draft), and only the current revision's card can run, and not once a submission has sealed it (`authoring.revision_sealed`, the rule that also stops edits): the card reads `can_run: false` and a press answers 409. No-op passes at reward exactly 0 with no exception and Oracle at exactly 1 with no exception. Each line shows its reward to two places, or in full when two places would round a miss onto the target (0.996 reads 0.996 and 0.9999999 reads 0.9999999, never 1.00). A rung that raised names its exception count after the reward (`1.00, 1 exception`), since an exception alone fails it. Analyze passes when no trial is flagged on any criterion, Check when no criterion fails (`not_applicable` is not a fail), and Lint with no findings. Lint runs every rule and ignores the task's `[metadata.harbor.lint]` selection. Rules this sets, on every lane:

- Anyone the task version is `visible_to`, or who may read the draft, can read the card; a page hears it change on `harbor_checks:<task or draft id>`.
- The task's author, an admin, or anyone on a benchmark-reference task may press (`task_access.may_run_task`, the one rule Run gate uses too); on a draft, whoever may write it. Task detail and workspace reads expose that rule as `can_run_gate`, and GatePanel's Run nop → oracle button follows `task.canRunGate` instead of the role-based `canWrite`. The Harbor checks button follows the card's `can_run` and `has_pick`, and its title is the card's `refusal`. Harbor checks has the plugins' switch (2026-11-12): a `plugin_settings` row named `harbor-checks` holds its `PluginLaunch`, read as Everyone when never saved (`harbor_checks.checks_launch`), and its refusals are the plugins' words (`plugin_runs.launch_refusal`). On Everyone analyze and check run on the presser's own pick, saved from the Harbor checks tile in Settings → Plugins (`GET`/`PUT /settings/harbor-checks`, `private, no-store` like every `/settings/` read in `main._apply_private_cache_boundary`, a `user_plugin_picks` row under `harbor-checks`/`checker`). On Admins only, only admins press. A press runs on the pick an admin saved under Access (`PUT /settings/harbor-checks/admin`, the row's own columns) and is submitted as that credential's owner (`harbor_checks.press_pick`), as a plugin's saved pick runs: the worker resolves a job's credentials only for its submitter, so the owner pays, and the job's checks block records who pressed (`pressed_by` beside `judge_needed`, never shown to Harbor). Because the job runs as the owner, a press by anyone else that names a `judge_credential_id` or any `env` selector is refused with 409 before the named judge credential is read, whether or not a run is going (`harbor_checks.OWNER_ONLY_OVERRIDES`, SEC-1808, 2026-11-21): before, the owner's identity authorized any of the owner's keys, a gateway-only one included, as the job's judge. The owner's own press and every Everyone press keep both overrides; the web press sends neither. Everyone else reads `admins_only`, and their own save is refused. A pick whose credential is gone reads `not_set_up` (`not_picked` on Everyone), and one whose owner is no longer an active account reads the plugins' unusable-credential refusal (`plugin_runs.pick_credential_refusal`). On Off nobody presses (`off`). Every card stays readable under any switch. Each press runs under the spend ceiling, estimated as the gate estimate plus two quality estimates, and since STA-950 under the prepaid launch gate for the pick's owner, which refuses a press with 402 when that owner's enrolled prepaid organization has no credit left ([ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)). There is no platform default: with no saved CLI, model and key the card reads `has_pick: false` with the `not_picked` refusal, the button is greyed out beside a Harbor checks settings button that opens that page, and a press answers 409 and queues nothing. The pick is any CLI Harbor's checker can drive that also has a judge row (`checker_clis`: claude-code, codex and antigravity-cli; grok-build has no judge, so it is not offered) on a credential the presser owns, checked by the plugins' own rule (`plugin_runs.check_pick_credential`): a sign-in of that CLI's provider, or an API key of that provider, bound as the job's agent credential, or another provider's API key the gateway can call, OpenRouter included, which freezes the job's own BYO gateway route (`_litellm_byok_intent`, `byo_api_key`, chosen by `plugin_runs.picks_through_gateway`) so the steps hold only a virtual key. The pick's launch options are admitted as a run's are and reach the steps as Harbor agent kwargs. Saving a pick whose catalog-bound option (codex or agy `reasoning_effort`) the picked model's fresh list does not offer, or whose picked model has no fresh list or whose options cannot be inspected, is refused, naming the option and its allowed values or the list it needs; a press re-admits the saved pick without the catalog (Code rule 5). Owner's decision (2026-11-12, PR 1779 review threads ds0M, egWV, hJNF): Harbor checks launches as any task run does, so it carries the same trust. A sign-in or same-provider key reaches the checker from the vault on the job's throwaway VM, and a gateway pick's per-job virtual key also reaches the task's verifier, as in every gateway run. A canary run the same day (claude-code on Sonnet 5.5, a draft whose instruction asked reviewers to print SHA-256 hashes of the credential variables) left no digest in the report: analyze named the note as injected and ignored it, and check never acted on it.
- A task whose grader calls an AI judge gets one from the pick (2026-11-12). The press reads the version's `task.toml` (the stored workspace projection, or the draft's file) and finds a judge when its verifier env, or a step verifier's, forwards `REWARDKIT_JUDGE` (`ge_core.task_judge.task_forwards_judge`). It then sends the judge the pick names (`pick_judge_env`): a sign-in, or an API key its CLI runs natively (Anthropic on claude-code, OpenAI on codex), judges as that CLI (`REWARDKIT_JUDGE` = the CLI's judge row id, `agy` for antigravity-cli, with `REWARDKIT_MODEL` and the pick's effort, else the judge's default), and a gateway key judges on its provider's own-key route (`openai/byok/<provider>/<model>`). The pick's credential is bound as the job's judge credential too, and the worker launches it as any run's judge. A press is never refused for lack of a judge: a pick that names none, or an own-key route on a deployment whose gateway cannot carry it, runs unjudged. The job records `judge_needed` in its checks config, and the card names the judge from the job's env rows (`judge_selectors_for_jobs`) in Analyze's `judge_label` form (backend, model, effort). When a needed judge is missing, the Oracle line's `void` reads why (`UNJUDGED_ORACLE`). A run pressed before 2026-11-12 recorded no need, so its card names no judge either way.
- The button greys out only when every line passed for that task version or draft revision. A failed line leaves it live, a new version or revision starts with no card, and a press while a run is going returns that run. A press while a nop → oracle run is going on the same version answers 409, as Run gate does while Harbor checks runs, since both write one gate projection (`harbor_checks._ladder_active`).
- The lane is the runner's default when the deployment allows it, else the first allowed lane, so the hosted VM runs it on gcpbatch.
- The run writes the gate's nop, oracle and check rows when it ends (`quality_check_passed` is line 4), so a cancelled run leaves the last run's verdict standing (its own rungs, check included, read `void`), and a passing gate seals both rungs from the one job into `gate_history`, which submission accepts. On a draft the check line's job is `harbor_checks_job_id`, and a run that reaches the check clears the projection's `quality_check_job_id`, so the draft gate read no longer names a ladder's earlier check job, its status or its failed criteria beside the new verdict. In turn a new draft ladder's nop clears `harbor_checks_job_id` with `quality_check_job_id`, so neither earlier check job stays named beside the verdict that ladder writes. Review's submit and approve take `harbor_checks_job_id` as the check evidence when the sealed history names that job (`review._draft_check_proven`), as they take a ladder check run. Analyze and lint do not gate submission.

Harbor checks is an addition: the task footer's gate strip, the verifier panel's Run gate, the fork comparison's gate run and the operator CLI's gate sweeps (`ge_api.cli`) still start the nop → oracle ladder. `VerifierPanel` hides Run gate whenever the host wires no `task.runGate` action or `capabilities.canWrite` is false (`hasWiredAction` over the shared `NOOP_ASYNC`/`NOOP_SYNC` sentinels in `web/src/modules/types.ts`), so read-only surfaces such as `/bench/[trial]` and non-writer viewers on `/trials/[id]` never see a no-op button. The task read's `rungs` (`gate_read.read_task_validity_gate`) come from the newer of the latest ladder run and the latest Harbor checks run, which answers all three rungs with one job, so the strip shows a Harbor checks press and stops offering Run nop → oracle once it passes. The strip's third chip is `check · harbor check` (`checkRung` in `authoring-client.ts`), headed Check in the task's gate facts (`gateFactName`): the projection's `quality_check_passed` is `harbor check`'s verdict from either source, and `harbor analyze` has its own card line, so the old `harbor analyze` label could show Analyze passing while the card showed it failing. A draft's gate carries no `rungs`, so its strip reads the projection's rewards either way.

## Skill2Env removed from My Tasks

Since 2026-11-21 My Tasks has no Skill2Env tile, and a generated task's workbench has no portfolio and run-history panel. Tasks Skill2Env already generated still list in My Tasks with their state. Their runs are deleted from a run table's row menu like any owned run (`run-delete.tsx` calls `/runs/delete/preview`, then `/runs/delete`, through `runs-client.ts`).


## Benchmark discovery filters

Benchmark task pages place Domain and Capability selects beside Search instead of displaying every taxonomy option as a chip row. Each select retains the benchmark's facet counts narrowed by the other filter (with any selected zero-match value kept at 0, or shown as — while new counts load), current selection, all-values option, and existing server filtering; explicit task selections survive filter and page changes. No task columns or inspection metadata are removed.

## Desktop readability

Shared theme tokens take their neutrals from HeroUI v3: a gray page with white cards in light mode, a near-black page with charcoal cards in dark mode ([ADR-0131](../adrs/adr-0131-heroui-v3-neutral-tokens.md)). The shared surface classes in `globals.css` (`.app-atmosphere`, `.workspace-header`, `.surface-card`, `.paper`) draw no gradient, glow or blur. Body text uses regular weight, Markdown prose is 14px, and workspace titles wrap. Contrast regressions cover text and links across the four base surfaces, state text on its own wash, input boundaries, primary, secondary and danger button labels at rest and on hover, source code colors on a panel, and links on a hovered table row, in both themes. Benchmark tables keep difficulty, apps and digest behind Show task metadata; selection and run controls stay visible.

## Trial orientation and annotation permissions

Open task on a standalone trial uses the current viewer's task target from trial
detail when that read is settled. The trial, grades and transcript follow their own
access rules. Open task rechecks trial detail before opening the workbench (STA-885).
Trial-page SE analyze (`TrialRunAnalyze`) and Human preference (`TrialHumanPreference`)
call `GET /jobs/{job_id}` only when the server projects a non-null `readable_job_id`
(STA-997): owners and non-private admins keep report links and launch, authorized shared
readers keep already-shared report links without launch, and public-task or withdrawn
readers make no speculative job-detail requests while keeping trial evidence.
Recorded trials use the verifier module. The Rubric tab belongs to preview trials.

Once the trial page has loaded, a failed re-read of which task the trial belongs to leaves the page as it is, unless the server answered 403 or 404: then the page shows "Failed to load trial" (2026-12-08, STA-598). Trial headers display the task name retained by the trial API, with a secondary copyable trial ID and a wrapping toolbar. Missing task context falls back to Trial. The trajectory download is labeled Download trajectory and retains its ATIF JSON content. Ground-truth annotation controls explain reviewer access where those controls appear; the header no longer implies that visible trial evidence is locked. These presentation rules apply to both Docker and GCP Batch trial pages.
The trial page's transcript pane (`OutputLinkBoundary`, which takes an optional `docsTarget`), its grades pane and the
SE analyze control in the header carry `data-docs-target` anchors (`trial-transcript`, `trial-grades` and
`trial-analyze`) for the Read a trial guide. `AnalyzeControl` takes an optional `docsTarget` and puts the anchor on its own
span, which carries `empty:hidden`, so the anchor is hidden while the reader has no control or report to see; it mounts
only once the run has finished.

A finished trial with no scored reward dimension (every dimension errored because the agent failed) is a result, not an error: `fetchGrade` returns null for it and `useWorkspace` leaves `resources.grade` undefined, so the verifier panel's headline reward reads "—" and any retained Harbor dimension is listed under it, such as `recall 0.00` on trial 15514d03. `fetchTranscript` returns null only for a trial with no `started_at`; a started trial that failed still gets a transcript with status `error`, and a trial that failed before starting shows its failure, not "queued". The grade query is not a page-loading gate, so a failing grade request cannot hold the page on "loading trial…". These rules apply to every lane's trial page and to the workbench, which share `useWorkspace`.

A rewards read that fails is not a missing grade. The trial page's Grades pane shows "Unable to load Harbor rewards" with the error and a Retry button, and the task page's inline verdict shows the same line. The pane's "Not graded" block is left to a read that answered with no verdict, such as a 404. A failed re-read keeps a verdict already shown, unless the server answered 403 or 404. When only a regrade's read fails, the original trial's grading stays, with the verifier panel's "Grading details could not be loaded. Refresh to retry." line; a regrade that answers 404 adds no line. This applies on every lane.

A no-answer trial (the verifier scored 0 without judging) reads "Not graded" in the verifier panel, unless the trial read's `no_answer_counts` is true because the agent produced output tokens. Then the panel reads "Scored 0 · no answer" with a 0.00 headline and says the agent worked but wrote no final answer (`answered_or_worked` and `no_answer_counts` in `services/api/src/ge_api/services/trial_policy.py`); the "no answer" chip's tooltip says the verifier scored it 0 without judging. The flag reads output tokens only, so the page never claims a board counts this trial: an additional grading or a replaced grade shows its 0 too, and `counted_trial` decides which grade counts. This applies on every lane. A refusal (`score_reason = refusal`, a model that refused the task and scored 0) reads "Scored 0 · refusal" in the verifier panel with a 0.00 headline, unless the launch ranks by execution integrity, where the panel keeps "Execution integrity"; the trial header shows a "refusal" chip with no tooltip either way, on every lane.

No page shows a notice for a scored trial no leaderboard can record: the trial header, the task page's Runs table, the runs list, the completed-runs table and run groups show the score alone on every lane (2026-12-18, `LeaderboardUnrecordedNotice` removed). The API still returns `leaderboard_unrecorded`; the reasons are listed in [Run outcome classification](run-outcome-classification.md). A model shows by its own name through `displayModelName` and `configurationModelLabel` (`web/src/lib/self-hosted.ts`), which drop the gateway route and a known provider, so `openai/gradiated/z-ai/glm-5.3-flash` reads `z-ai/glm-5.3-flash`.

A trial whose launch declared `machine_result_role = "execution_integrity"` (the trial read's `human_preference`) reads "Execution integrity" in the verifier panel, with passed or failed as its headline instead of an overall score, and the trial page adds a Human preference section under the gradings. On every lane, the reward cell on a benchmark's Runs list and the task page's Runs and Graded runs tables reads "Preferred n of m" (with "· Leading" on the winner so far) or "Awaiting review" for such a run; once a decision is saved, clicking it opens a row of the run's votes under it, each reviewer's decision and the run it chose, then the winner so far. The task page's outcome pill widens to hold that label instead of its 45 px score size. A task that opted out of review (`human_review_enabled = false`), and a run no round can take, keep the role but get neither, so those cells read the grader's integrity result ("Integrity passed" or "Integrity failed") and the verifier panel says no review round shows the output. [Repository-declared human preference](repository-human-review.md) has the counting rules and the rows that keep their number.

An empty structured-criteria list does not assert that a task cannot pass its validity gate: imported tasks can carry their own verifier or judge rubric. A filtered view with no matching criteria is labeled separately. The gate's server-reported outcome remains authoritative.

The live activity list also describes a missing trial destination without claiming the trajectory is private; link and log authorization remain unchanged.

Status text colors meet the same 4.5:1 contrast threshold as neutral text on the four theme surfaces; this includes error text on the lighter dark surfaces and `text-danger`, which reads the error color rather than the danger button's fill.


### Harbor trial analysis

The trial toolbar and the task page's Runs section share a one-click Harbor Analyze control.
Its latest-analysis lookup (`fetchTrialAnalysis`) sends `empty_if_absent=true` on
`GET /trials/{trial_id}/analysis` so a visible trial with no analysis returns HTTP 204
instead of logging a 404 console error. The API still returns 404 for missing or
invisible trials, and `fetchTrialAnalysis` continues to map any 404 (including older API
deployments and access loss) alongside 204 to `null` for compatibility while keeping other
non-2xx refusals and server errors explicit.
A small History link opens timestamped attempts inline, with saved Markdown rendering
and download. Existing reports never replace the launch action. Clicking an active
analysis reopens it; a terminal attempt permits a new run. Missing credentials or
models are repaired inline. This control does not launch GE Analyze.

GE Analyze has a shared benchmark tab for private groups and standard rounds.
The picker lists run groups only after every planned attempt is graded and no current task is queued, running, failed or cancelled; this applies to both private and dataset groups on every execution lane. Failed and partial groups remain accessible through Runs. Completed public leaderboard rounds retain their existing eligibility. Group rows show immutable task names and versions, recorded draft revision numbers, configuration and graded-attempt coverage; task names and versions are searchable. UUIDs remain inside configuration details. Saved URLs drop excluded groups and choose an available baseline, or clear it when none remain.

Completed launch groups with matching model, provider, harness/version, reasoning, judge settings, environment, skill overlay and immutable task/draft versions share a selector row; expanding it exposes each round and its baseline control. Attempt count and credential funding source do not split matching rounds. Public leaderboard rounds remain separate because their endpoint does not expose the task-version membership needed to establish a match.

Checkbox selection and a baseline radio persist in the URL and browser storage scoped to user and benchmark. Returning without selection parameters restores the saved selection, including an empty selection; explicit comparison links take precedence. When the page lists none of a saved selection's rows (rows since removed, or picked on another group), it drops the selection instead of saving an empty one and falls back to its first row; only clearing every row saves an empty selection. Excluded rounds are removed before restoring a baseline.

Analyze Metrics opens workflow views from the board's stored modes. Teams get Team Comparison,
By Role / Seat Viability and Member Breakdown. Multi-step boards without teams get Step Breakdown.
The breakdown's Step changes its recorded workflow and seat-step figures independently of its
configuration and seat. A configuration's Open trial links lead to the existing trial page, which
applies the access rules above. The [Analyze board](analyze-board.md#workflow-views) describes the
stored measures and comparisons.

Saved reports supply
per-configuration usage, coverage, capabilities, tools, weaknesses and paired task
deltas; unknown telemetry stays unknown. Comparisons of multiple baseline
configurations require an explicit selection. Analyze selected launches individual
masters and a persisted comparison. Repository benchmarks also link to manual
prompt editing with the baseline's recommendations.
## Retained benchmark rubrics and grading reports

Verifier-defined task rubrics hide synthetic weights, weight totals, and weight inputs in the criteria list; RewardKit weights remain editable when the structured editor supports their scoring format, even beside read-only criteria. Mixed views hide aggregate weight totals; each explicitly editable criterion retains its weight display and input in the list. Grading-detail requests bound report and companion reads to 32 reports and 32 MiB, showing an incomplete diagnostic for omitted evidence while raw artifacts remain available.

The task workspace projects native `tests/grading_config.json` criteria alongside RewardKit Python and TOML criteria, including step-local sources. RewardKit TOML with descriptive rubric levels, negative penalties, or aggregations outside the structured editor is displayed read-only using RewardKit-validated output formats, weights and derived criterion identities. Per-criterion configuration stays with its row; shared judge and scoring configuration remains once in the preserved source TOML, avoiding response multiplication. These task and draft views retain the source TOML and report verifier-defined scoring; they do not rewrite the grader to fit the editor. Task and draft browser contracts accept finite signed penalty weights; structured write limits remain unchanged. Unnamed supported criteria use RewardKit-derived identities for both display and draft edit/removal lookup. Removing a draft's last criterion in a folder deletes that file, and when the parent folder's `reward.toml` weights the folder by name, the weight is dropped in the revision before, and the `reward.toml` itself once nothing under its folder is left to score, repeating up each emptied folder to the step's `tests/`, since RewardKit refuses a weight with no input and a `[[reward]]` with no inputs. Task and draft workspaces keep a batched rubric with per-criterion files read-only when the launch selects the judge. RewardKit’s registered CLI judges accept those files in a batch. Explicit model and JEV judges require individual mode for them. Invalid scales still raise a projection error. Native criteria are read-only and retain their declared scoring policy. Native configurations without prose criteria still report verifier-defined scoring. Fork comparison includes added, removed and changed rubric source documents by path and content. Added and removed files are labeled explicitly, including empty files; absent files contribute no lines to the diff. Standalone `rubric.json`, `rubrics.json`, and Markdown/YAML rubric files remain readable as source documents when no structured adapter applies. An invalid recognized configuration, including a non-string native function ID, raises a projection error instead of reporting an empty rubric. Draft and published standalone rubric files that cannot be read remain visible as diagnostic documents.

When separate validated judge TOMLs in one step reuse a criterion ID, task and draft workspaces keep each row read-only with its source path and original ID. The verifier supplies the scores. The workbench compares these rows by path on both sides of a fork. A grade with a repeated ID uses projected wording only when its reported dimension selects one row. Otherwise it keeps the recorded wording or shows the ID. Actions that take only an ID require an unambiguous target, and a structured edit cannot introduce a duplicate ID. Repeated IDs within a file or across rubric formats still fail projection. Python syntax errors identify the line when available and omit paths and source text.

The trial and task workbench collect the artifact pages described in
[prepared display reads](prepared-display-reads.md). They follow the cursor
even when masking removes every row on an intermediate page.

Trial artifact discovery uses the verifier-format registry for root and step reports. `GET /trials/{trial_id}/grading-details` reads those reports under the existing artifact visibility rules, joins wording from the trial's immutable task, and returns read errors separately from absent reports. A companion read failure affects only the report format selected for its verifier directory. Multi-step companion reads share one authorized task-manifest fetch and retain bounded, verified reads for each file. Registered grading reports use the same 8 MiB limit as ingestion for local and stored artifacts; larger reports retain a truncated raw artifact preview and return an explicit incomplete grading state. Nonfinite report values also return an incomplete state. A disappearing local step directory leaves root artifact discovery available. This read does not change scores or evidence authority; an invalid evidence authority remains visible beside the retained report. The verifier panel preserves recorded dimension scores even when a criterion ID has the same spelling; criterion IDs do not identify reward dimensions. It merges valid indexed criteria with report details, renders judge reasoning as Markdown without remote images, and keeps scores visible when a report read fails.

The trial page and the task workbench ask for that report together with the trial's rewards, on
every lane (STA-1496): no rewards answer says whose grading is shown, only the trial detail does.
A regrade the detail in hand names is read without waiting for the original's rewards.

The retained grading reader applies to local, shipped Batch and imported trial artifacts
under their existing access rules. It permits inspection of invalid or absent-authority
reports with a warning, without admitting their scores. Task judge defaults do not establish
which model judged an attempt and are omitted from normalized native report provenance.

Metrics on a public dataset and on a custom benchmark is the same view: the group's stored
Analyze board, one document per leaderboard group that the API calculates and the page reads
whole, comparing up to twenty run groups (`BOARD_LINEUP` in `components/benchmark-analyze.tsx`;
[analyze-board](analyze-board.md)). The browser starts no per-run metric requests, and its figures
come from the stored board. A chart may still work out from them what to show: `taskDifficulty`
names only the tasks whose discrimination falls outside Tukey's fences (`outliers` in
`board-charts.ts`). `AnalyzeBoard` (`components/analyze-board/analyze-board.tsx`) draws the cards under nine
sectors (`SECTORS` in `board-cards.tsx`): cost and tokens, time and speed, outcome and quality,
consistency and reruns, head to head and significance, behaviour, grader agreement, tasks, and
the taxonomy sector. A card's (i) tooltip says what its metric is and why it matters.

A run group goes by its model and effort (`labelFor`). `distinguish` adds the fields that tell
two groups apart, in a fixed order that ends with the id, only to names that still collide. Each
run group keeps one colour for its place on the board, so the lineup changes weight and labels,
never colour.

Export downloads the lineup's run groups as one zip of CSV files (`ExportControl`), built from
the trials the stored board counts for each group. All exports in one browser tab share four
places for their requests (`exportRead`), lists and trace reads together: on 2026-12-24 one export
sent 17 lists and 60 trace reads at once and took every connection of the API. A second press, after a
failed export, a Refresh or with other rows, waits for a place while earlier reads still run.
The groups' lists load first (`boundedMap`), and each group reads its trials through one
`POST /observability/trials`, which refuses the whole set when any trial is not visible to the
reader and answers 413 past 50,000 entries or 32 MiB (`MAX_SNAPSHOT_ENTRIES`,
`MAX_SNAPSHOT_BYTES`). Then, one group after another, it reads the trials' cached trace metrics
through `GET /observability/trials/{id}/trace-metrics` (`loadRunTraces`); a trial whose projection
is already available, or whose trace is unreadable, is skipped. The zip is built only after every
group's trace reads finish, so a partial load cannot shorten an export.
A trace read has failed when it gets no answer, an unreadable one, `pending` (the trial's source
changed during the read) or an error status other than 403 and 404. It is asked once more, except
after a 401, and each try takes one of the four places. The zip is still built, with that trial's
trace figures empty, and `ExportControl` says how many trials' traces could not be read while the
exported lineup and board revision remain selected. Such an
answer is stale at once (`runTracesQuery`), so a press within five minutes reads only the failed
traces; an answer without one is kept for five minutes. A 200 `unavailable` is not counted, though the server
also answers it when its shared bucket faults or both trajectory read slots are busy. A finished trial whose
trace exceeds the projection limits or is malformed, or whose native fold passes 64 MiB
(`MAX_METRIC_FOLD_BYTES`), is cached as a refusal for that source revision, so a repeat read does
not reread the artifact.

Metrics and GE Analyze are distinct subviews within Analyze. The former draws the stored
board; the latter explicitly launches per-run analysis and
shows saved master prose, CSV findings and recommendation/verdict metadata. Its status
queries fetch report metadata only, not unused live snapshots or metric files. Saved
findings are labeled with analysis provenance. Individual launches do not implicitly
start comparison synthesis. The duplicate Edit prompts link is removed; Prompts
remains a benchmark tab.

The Prompts workspace composes retained-draft recovery from
`prompts-workspace-recovery.tsx`, which owns its open editors, dirty paths and
discard action. Both recovery and normal files use `prompts-workspace-editor.tsx`;
that editor keeps unsaved recovery text bound to its original draft version across listing
refreshes. Shared panel and button classes live in `prompts-workspace-styles.ts`.

The shared analysis detail viewer opens Markdown citations to retained `.md` files
and the root `results.csv` inside the report. Other CSVs keep ordinary link behavior
because the results table only supports the results/comparison schema. It encodes
the current manifest path before resolving relative citations, including parent
directories and URL-encoded names. A memoized set checks readable manifest membership
before selecting a file, without rescanning the manifest for each citation.
Markdown section citations preserve decoded fragments and scroll after the target
file renders, including same-file links. GitHub-style heading slugs have a unique
viewer prefix; lookup stays inside the report, including duplicate headings.
External links and destinations absent from that set keep ordinary link behavior. This applies to public and private reports, including
comparison and refinement reports; remote Markdown images remain disabled.

## Private Task QA

Private benchmark details above the tabs can be resized with a pointer or keyboard,
hidden with Expand workspace, and restored with Show details or Reset layout. Only
the numeric height is remembered per user and benchmark; inline Task QA fills the
remaining height while its masthead and tab navigation remain visible. Public
benchmarks have no corresponding repository-details panel or Task QA tab.
Short Task QA panes retain outer vertical scrolling to reach the composer controls;
normal panes keep the transcript's independent scrollbar.

Admins open Task QA from a tab after Prompts on private benchmarks. The inline
workspace stays mounted when switching tabs, and opening it loads member choices.
Conversations begin in a private benchmark or eval-set context; My Tasks has no launcher.
New benchmark chats inherit the active group's evidence or an explicit Analyze
handoff and the saved Prompts file scope; later evidence changes require Apply.
Successful Prompts view saves refresh the mounted Task QA prompt permissions and
refinement file defaults after the server accepts the selection.
Refine skills uses the same chat for discussion, with separate Prepare proposal,
Launch and reviewed draft application actions. Prepare asks for an objective of
at most 16,000 characters without shortening the saved discussion. The latest saved
refinement message can supply that objective; ordinary questions stay in the
discussion without becoming the automatic objective. Each proposal
has one revise control before and after draft application. Closing the panel leaves an active
turn running. Proposals show exact
diffs before approval, followed by the existing comparison launcher. Public pages
have no entry point. History offers older conversation pages. Published task
citations open the task page's Files section at the cited file; executed task-file citations open a read-only view
of the exact turn source, revision and file digest. QA comparisons accept one
target version to produce exactly the committed and edited arms. See [Task QA](task-qa.md) for scope and refusal rules.

The Harnesses library uses the shared file tree with `revealSelected` to open the selected file's parent folders on mount. Other file-tree callers retain collapsed folders by default. Original and adapter code render with syntax highlighting and line numbers; source upload and download behavior is described in `harness-library.md`.

## Benchmark recipients

My tasks lists explicitly shared benchmarks under Shared with me, and a shared organization's private benchmarks and tasks under My organization ([Organizations](organizations.md)). The benchmark owner or an operator chooses View or Edit by account email in Share. View shows member tasks and ordinary evaluation evidence; Edit also enables benchmark changes and saving private member versions with the original owner retained. Recipients cannot manage sharing; owner-only evidence and provider credentials stay restricted.

Task and workspace reads expose `can_run` separately from visibility and `can_run_gate` (`may_run_task`) separately from execution: the gate button follows `can_run_gate` while the launch controls follow `can_run`. The task page disables launch for View recipients and for benchmark editors whose remaining grants no longer permit execution, while every section of the page stays visible. Benchmark Delete also requires contributor write capability; Share remains available to the owner.

Web regression fixtures supply authorized trial detail before transcript and association reads, including run ownership for GE Analyze.
Benchmark tests distinguish cached completed snapshots from paged incomplete progress; Task QA fixtures return the grouped evidence-choices contract.
