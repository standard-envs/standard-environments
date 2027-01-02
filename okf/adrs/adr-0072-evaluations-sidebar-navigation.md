---
type: adr
title: "ADR-0072: Hub sidebar navigation and category views on /tasks"
description: "Convert /tasks into a left-sidebar workspace backed by ?section= and ?tab= query parameters while placing each existing section inside its category."
resource: "web/src/app/(app)/tasks/page.tsx"
tags: [adr, frontend, tasks, evaluations, navigation]
status: stable
timestamp: "2026-12-21"
sources:
  - "web/src/app/(app)/tasks/page.tsx"
  - "web/src/app/(app)/tasks/tasks-sections.ts"
  - "web/src/app/(app)/tasks/tasks-extensions.ts"
  - "web/src/app/(app)/tasks/tasks-surface.tsx"
  - "web/src/app/(app)/tasks/eval-library.tsx"
  - "web/src/app/(app)/tasks/eval-artifacts.tsx"
  - "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-task-page.tsx"
  - "web/src/app/(app)/tasks/edd/edd-workspace.tsx"
  - "web/src/app/(app)/tasks/edd/edd-architecture-bar.tsx"
  - "web/src/app/(app)/tasks/edd/edd-drafts.tsx"
  - "web/src/app/(app)/tasks/edd/edd-library.tsx"
  - "web/src/app/(app)/tasks/tasks-surface-extensions.tsx"
  - "web/src/app/(app)/tasks/traces/[groupId]/page.tsx"
  - "web/src/app/(app)/tasks/benchmarks-pane.tsx"
  - "web/src/app/(app)/tasks/tasks-pane.tsx"
  - "web/src/app/(app)/tasks/organization-work.tsx"
  - "web/src/components/agent-traces.tsx"
  - "web/src/lib/docs-targets.ts"
  - "web/src/lib/docs-context.tsx"
related:
  - "okf/adrs/adr-0090-sandboxes.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/architectures/organizations.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/in-app-docs.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1106"
  - "https://linear.app/standard-environments/issue/STA-1108"
  - "https://linear.app/standard-environments/issue/STA-1109"
  - "https://linear.app/standard-environments/issue/STA-1110"
  - "https://linear.app/standard-environments/issue/STA-1911"
  - "https://linear.app/standard-environments/issue/STA-2100"
---

# ADR-0072: Hub sidebar navigation and category views on /tasks

Superseded by [ADR-0132](adr-0132-persistent-left-navigation.md) (STA-2060, 2027-01-01).
For Eval planner in the persistent sidebar, see [ADR-0134](adr-0134-hosted-eval-planner.md).
For EDD repository actions and their draft checks, see [ADR-0133](adr-0133-hosted-edd-whiteboard.md).

Agreed in [STA-1106](https://linear.app/standard-environments/issue/STA-1106) on 2026-12-21. Implemented across [STA-1108](https://linear.app/standard-environments/issue/STA-1108), [STA-1109](https://linear.app/standard-environments/issue/STA-1109), and [STA-1110](https://linear.app/standard-environments/issue/STA-1110).

## Context

`/tasks` (**Evaluations**) currently stacks six distinct surfaces inside one vertically scrolling container: **My benchmarks**, **Shared with me**, **My organization** (both teammates' benchmarks and teammates' tasks), **Drafts**, **Agent traces**, **Forks**, and **Tasks**, plus inline creation forms and cross-table run selection. Because every surface competed for vertical space, `Drafts`, `Forks`, and `Tasks` were capped to four visual rows with `FourRowScroll` and `Collapse`/`Expand` controls (`#2167`), leaving no room to add upcoming **Evals** and **Workflows** workspaces.

## Decision

[STA-1911](https://linear.app/standard-environments/issue/STA-1911) renames Evaluations to Hub.
Keep `/tasks`, its sidebar and the scrollable pane driven by `?section=` and `?tab=`.
Remove the Hub banner and keep a screen-reader heading. Place the task and fork totals
and the two benchmark actions in the My benchmarks tab. Retire blank task creation
in the browser. Existing drafts still open in the editor used by Edit and Fork to edit.

1. **Core left sidebar plus build-time deployment sections** (core items ordered top to bottom in `CORE_TASKS_SECTIONS`):
   - **My benchmarks** (`benchmarks`, default on `/tasks`) — shows the benchmark count badge and hosts **My benchmarks**, conditional **Shared with me** (`?tab=shared`), and conditional **My organization** benchmarks (`?tab=organization`).
   - **Tasks** (`?section=tasks`) — shows the authored-task count badge and consolidates **Tasks** (default), **Drafts** (`?tab=drafts`), **Forks** (`?tab=forks`), and conditional **My organization** tasks (`?tab=organization`) into a `role="tablist"` sub-tab bar inside the pane.
   - **Evals** (`?section=evals`) — no count badge; lists the caller's evals where refinement is set up and is blank elsewhere (STA-1394, [ADR-0086](adr-0086-refinement-service.md)). The `tasks-evals` docs target points here.
   - **Eval library** (`?section=eval-library`) — no count badge; defaults to **Tasks**, listing the caller's own eval tasks newest first in viewer-local date groups with search, project, status, publication and file filters, cursor `Show more`, and links to each eval page's task anchor where refinement is set up, and adds a URL-synced **Saved artifacts** view (`?view=artifacts`, optional `artifactSection` and `artifact`) for owner artifact browsing, preview and pinned `se eval pull` copy (STA-2073); elsewhere it shows the shared refinement-off/refusal status message (STA-1872). The `tasks-eval-library` docs target points here.
     When a valid `artifactSection` filter is active, a selected artifact from another section is dropped in URL parsing and cleared in both view state and URL updates (STA-2114); `All` and an invalid `artifactSection` keep the selected artifact.
     Signed-in owners can choose **Save to library** on an Eval library task and follow **Open saved artifact** to its saved build. The **Saved artifacts** manifest offers **Delete** for a matching, valid revision. It clears that artifact's selection after confirmation and a successful response. Session authorization and revision checks follow [ADR-0132](adr-0132-eval-library-artifacts.md).
   - **EDD** (`?section=edd`) — no count badge; hosts the caller's Eval-Driven Development boards (`Board` by default, `Paths & Probes`, `Seed First`, and `Agent Loop & QA`, with per-tab counts and a collapsible Architecture & Model Track drawer) plus Brief and Validate & Compose preview dialogs where refinement is set up; elsewhere it shows the shared refinement-off/refusal status message (STA-2083, STA-2184, [ADR-0133](adr-0133-hosted-edd-whiteboard.md)). `?board=` and `?view=` name what it shows; a board that is answered 404, also after it had loaded, reads "Board not found." with no Retry and hides Delete board, Brief, Validate & Compose and Save to Evals / Update in Evals, and so does an id no board can have, before any answer, so a crafted link cannot reach the copied `se eval pull edd` command. Unsaved work is kept per board in the mounted workspace (`edd-drafts.tsx`), and a save lays only the edited fields over a fresh read of the board. The `tasks-edd` docs target points here.
     Every signed-in owner, read-only identities included, can choose **Save to Evals** (or **Update in Evals** once saved) on a loaded board and follow the `Saved in Evals` link to the copy (STA-2109, STA-2184). The link and the pinned `se eval pull` command come from the board's stored `eval_artifact`. Session authorization follows [ADR-0132](adr-0132-eval-library-artifacts.md).
   - **Workflows** (`?section=workflows`) — shows **Agent traces** (`AgentTraces`) without a count badge for every signed-in user. The API checks folder access independently of plugin settings ([STA-1136](https://linear.app/standard-environments/issue/STA-1136)).
   - **Refinements** (`?section=refinements`) — shown to every signed-in user with no count badge. The `tasks-refinements` docs target points here (STA-1947), and `Refinements` wraps its content in a focusable `data-docs-target="tasks-refinements"` container. `?section=refinement-sessions` redirects here; the admins' `Collect sessions` switch and collected runs moved to Settings → Plugins → Workflow refinement ([ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md)).
   - **Deployment sections** — `tasks-extensions.ts` (`EXTRA_TASKS_SECTIONS`) and `tasks-surface-extensions.tsx` (`EXTRA_TASKS_SECTION_BODY`) let a deployment append sections after the core ones at build time via `composeTasksSections` (verified at module load by `verifyTasksSectionBodies`), optionally filtered by `audience` (`sectionVisibleTo`, refusing disallowed direct URLs with `"{label}: not available for this identity."`) and receiving the raw `?tab=` parameter without sidebar counts; `audience` hides a section on the page and is not an access check (the API behind a section enforces access). Set `docsFollowTarget` on a deployment section to give its sidebar link a docs Follow key. A server may add sections below the core ones ([ADR-0090](adr-0090-sandboxes.md)).
2. **Category-aligned placement and scoped reads**:
   - Split `OrganizationWork` (`web/src/app/(app)/tasks/organization-work.tsx`) around one shared `useSharedOrganization` hook so `BenchmarksPane` reads teammates' benchmarks into `OrganizationBenchmarksCard` (under **My benchmarks**) and `OrganizationTasks` reads teammates' tasks (under **Tasks**), preserving zero reads for accounts not in a shared organization.
   - Scope section-specific queries (`useSharedBenchmarks`, `useOrganizationBenchmarks`, `useDraftList`, `usePersonNames`, `OrganizationTasks`, `AgentTraces`) to their owning section while keeping header/sidebar counts on the shared shell. `useInfiniteOwnTaskRows`, `useOwnTaskRows`, and `useCustomBenchmarks` are enabled only on `benchmarks` and `tasks` (plus `useInfiniteOwnTaskRows` and `useOwnTaskRows` while `picked.size > 0`), and the `benchmarks` and `tasks` sidebar counts render only while their corresponding query is enabled, so inactive sections (`evals`, `eval-library`, `edd`, `workflows`, `refinements`, and deployment sections) neither issue those REST reads on cold load nor display stale cached counts after an invalidation.
3. **Preserved shared shell state**:
   - Keep `IdentityTasksSurface` mounted (keyed only by `identity.userId`) across `?section=` and `?tab=` switches so the benchmark form state, its lock with `SelectionRun` and the picks across **Tasks** and **Forks** survive section changes.
   - Remove the `/tasks`-only `FourRowScroll` caps and `SectionHeaderBar` collapse toggles once `Tasks`, `Drafts`, `Forks`, and `My organization` tasks live in separate full-height sub-tabs (preserving sticky headers, `Tasks` infinite scroll, and `Forks` / `My organization` pagination).
4. **Layout frame & in-app docs parity**:
   - Outer shell obeys `web/src/components/layout-frames.test.ts` (`overflow-clip`, `min-h-0`, `min-w-0`, explicit `grid-cols-1`, responsive horizontal strip below `md` and `220px` left rail on `md+`).
   - `TasksNavShell` (`web/src/app/(app)/tasks/tasks-nav-shell.tsx`) owns that rail and is reused by `tasks-surface.tsx`, `tasks/workflows/layout.tsx` (via `WorkflowsNavShell`), and `tasks/traces/[groupId]/page.tsx` (STA-1750). Detail pages omit `WorkspaceHeader`, list counts, and create forms so no extra list queries run, and reveal the active link with `scrollIntoView` below `768px`. `WorkflowsNavShell` highlights `Refinements` only when the pathname matches `/tasks/workflows/<workflowId>/rounds/<roundId>` and `searchParams.getAll("from")` holds a single `"refinements"` value; all other workflow detail routes and trace group pages highlight `Workflows`. Run and trace group viewers (`workflow-run.tsx`, `trace-group.tsx`) use `h-full` inside the rail grid so the mobile strip is not clipped.
   - Extend `DocsProvider.showInApp` (`web/src/lib/docs-context.tsx`) to navigate on `?tab=` changes alongside `?section=` changes on the same pathname, leaving `DOCS_TARGETS[].view` exclusively for `CUSTOM_BENCHMARK_VIEWS`, and bind `tasks-custom-benchmarks`, `tasks-table`, `tasks-forks`, `tasks-refinements`, and `tasks-agent-traces` to their respective `?section=` / `?tab=` URLs.

## Alternatives Considered

- **Separate App Router sub-routes (`/tasks/benchmarks`, `/tasks/drafts`, `/tasks/forks`, `/tasks/evals`, `/tasks/workflows`)**: rejected because it forces route rewrites, redirects, and shared layout state gymnastics to preserve cross-table `SelectionRun` selections across `Tasks` and `Forks`, whereas `/tasks?section=&tab=` retains the existing `/tasks` URL and matches `/settings` with minimal code.
- **Nested child links for `Drafts` and `Forks` directly inside the left sidebar**: rejected to keep the sidebar strictly four top-level categories matching the mockup while consolidating `Tasks`, `Drafts`, `Forks`, and org tasks inside the `Tasks` pane.
- **Keeping `My organization` combined under `My benchmarks` or adding extra sidebar rows for `Shared with me` / `My organization` / `Agent traces`**: rejected because each item belongs in its functional category (`Shared with me` and org benchmarks under **My benchmarks**; org tasks under **Tasks**; `Agent traces` under **Workflows**), keeping the sidebar clean and predictable.
