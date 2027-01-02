---
type: adr
title: "ADR-0132: Persistent left sidebar navigation, default /tasks landing, and contextual Settings sidebar"
description: "Replace the global top navbar and /tasks-only sidebar with one persistent 240px left sidebar, default landing on /tasks, a bottom-left user profile popover, contextual Settings sidebar mode, and a right-docked xl DocsDock."
resource: "web/src/components/app-shell.tsx"
tags: [adr, frontend, navigation, sidebar, tasks, settings, docs]
status: stable
timestamp: "2027-01-01"
supersedes:
  - "okf/adrs/adr-0072-evaluations-sidebar-navigation.md"
sources:
  - "web/src/lib/app-path.ts"
  - "web/src/lib/nav.ts"
  - "web/src/components/app-shell.tsx"
  - "web/src/components/app-sidebar.tsx"
  - "web/src/components/user-profile-menu.tsx"
  - "web/src/components/shell-footer-extensions.tsx"
  - "web/src/components/profile-gate.tsx"
  - "web/src/components/command-palette.tsx"
  - "web/src/components/docs/docs-dock.tsx"
  - "web/src/lib/docs-context.tsx"
  - "web/src/lib/docs-targets.ts"
  - "web/src/app/(app)/tasks/tasks-sections.ts"
  - "web/src/app/(app)/tasks/tasks-surface.tsx"
  - "web/src/app/(app)/tasks/traces/[groupId]/page.tsx"
  - "web/src/app/(app)/tasks/build/page.tsx"
  - "web/src/app/(app)/settings/settings-surface.tsx"
related:
  - "okf/adrs/adr-0072-evaluations-sidebar-navigation.md"
  - "okf/adrs/adr-0090-sandboxes.md"
  - "okf/architectures/ui-lab-consoles.md"
  - "okf/architectures/docs-rendering.md"
  - "okf/architectures/trace-data.md"
links:
  - "https://linear.app/standard-environments/issue/STA-2047"
  - "https://linear.app/standard-environments/issue/STA-2060"
---

# ADR-0132: Persistent left sidebar navigation, default /tasks landing, and contextual Settings sidebar

Agreed on [STA-2047](https://linear.app/standard-environments/issue/STA-2047) (`ASK-2047-PLAN`) on 2027-01-01 and implemented in [STA-2060](https://linear.app/standard-environments/issue/STA-2060). Supersedes [ADR-0072](adr-0072-evaluations-sidebar-navigation.md).

## Context

Under [ADR-0072](adr-0072-evaluations-sidebar-navigation.md), authenticated routes stacked a `62px` global top navbar (`AppShell`) over a `/tasks`-only `220px` left rail (`TasksNavShell`, `WorkflowsNavShell`) and horizontal section strips in `/settings` and hosted Agent Control Plane views. Meanwhile `/` redirected to `/benchmarks` and required a top-bar `Hub` item to reach `/tasks`.

## Decision

1. **Default landing on `/tasks` (`web/src/lib/app-path.ts`):**
   - `DEFAULT_APP_PATH` changes from `"/benchmarks"` to `"/tasks"`, updating root `/` redirect, auth return fallbacks, brand links, and public docs "Open in the app" links in one place while keeping `/tasks` outside PostHog recording (`app-analytics.tsx`).
   - `"Hub"` is removed from `CORE_NAV` (`web/src/lib/nav.ts`); the hidden `/review` row remains so `RouteStub` continues refusing `/review`.
2. **Persistent `240px` left sidebar on desktop and HeroUI v3 `Drawer` on mobile (`web/src/components/app-sidebar.tsx`, `app-shell.tsx`):**
   - Desktop (`md+`, `>= 768px`) renders zero top navbar: `AppShell` uses a clipped grid (`grid-cols-1 grid-rows-[auto_1fr] md:grid-cols-[240px_minmax(0,1fr)] md:grid-rows-1`) with a `240px` left `<aside>` holding the brand link, `Quick jump… ⌘K` button, grouped navigation (**Workspace**: `My benchmarks`, `Tasks`, `Evals`, `Eval library`, `EDD`, `Eval planner`, `Workflows`, `Refinements`; **Explore**: `Benchmarks`, `Harnesses`, `MCP`, `Campaigns`; optional deployment sections from `EXTRA_TASKS_SECTIONS` and `EXTRA_NAV_ITEMS`), and the bottom-left account menu.
   - Mobile (`< 768px`) renders a `48px` (`h-12`) `md:hidden` header with a hamburger trigger (`aria-label="Open navigation"`), brand link, and quick command-palette trigger, opening a HeroUI v3 `Drawer` (`placement="left"`) containing the same sidebar tree and account menu.
   - `TasksSectionMeta` (`web/src/app/(app)/tasks/tasks-sections.ts`) adds optional `children?: readonly TasksSectionChildMeta[]` so deployment sections such as Agent Control Plane render their child links directly in the sidebar without inner horizontal navbars.
   - The global sidebar displays zero count badges, preserving the `STA-1918` zero-extra-REST invariant on non-`/tasks` routes. `TasksNavShell`, `tasks/workflows/layout.tsx`, and `WorkflowsNavShell` are removed; `activeWorkflowsSection` and active-route matching live in `web/src/lib/nav.ts` (preserving `?from=refinements` highlighting on workflow round plans).
   - **Eval planner** (`/tasks?section=eval-planner`) opens the newest plan, or the App library when there is none, and uses `tasks-eval-planner` for Follow. See [ADR-0134](adr-0134-hosted-eval-planner.md) for plan links and saves.
   - `CommandPalette` (`web/src/components/command-palette.tsx`) indexes all visible `TASKS_SECTIONS` (and their `children`), visible `NAV` routes, and `Settings`.
3. **Bottom-left user profile popover and neutral public-core seams (`web/src/components/user-profile-menu.tsx`, `shell-footer-extensions.tsx`):**
   - Only the account row (`Avatar` initials + display name from `ProfileGate` context or `identity.displayName`/`email` + email or local dev role subtitle; never `identity.userId`) is pinned at the bottom of the sidebar; hosted balance stays inside the popover rather than pinned front-and-center (`ASK-2047-PLAN`).
   - Clicking the single HeroUI v3 `Button` trigger (`[data-user-menu-trigger]`) opens a HeroUI v3 `Popover` (`placement="top start"`) with optional `EXTRA_USER_MENU_HEADER_SLOTS`, `Settings`, optional `EXTRA_USER_MENU_ITEMS`, a two-button Light/Dark `Theme` toggle (`dataset.theme` + `localStorage["ge.theme"]`), `Docs`, `Command palette (⌘K)`, the local dev role switcher (`isDevelopment !== false`), and OIDC `Sign out` (`isDevelopment === false`, preserving `clearDocsRecovery()`, `clearBenchmarkSession(queryClient)`, `await signOutAccount()`).
   - Header slots receive `onNavigate` from `UserProfileMenu`. Calling it closes the popover and any enclosing mobile drawer even when the URL stays the same.
4. **Contextual Settings sidebar mode (`web/src/components/app-sidebar.tsx`, `settings-surface.tsx`):**
   - On `/settings`, the left sidebar switches to Settings mode: `← Back` (returning to the prior non-Settings route or `/tasks`), Settings sections grouped from `SETTINGS_SECTIONS` data into **Account** (`profile`, `credentials`, `api-keys`), **Workspace** (remaining non-admin sections), and **Administration** (`admin` and `owner` sections), plus `<AnalyticsChoicesButton />` and the role chip above the user profile trigger.
   - `SettingsSurface` removes the horizontal tab bar while keeping all `/settings?section=<id>` URLs, audience checks, and `data-docs-target` / `data-docs-follow-target` attributes unchanged.
5. **Right-side `DocsDock` and `xl` modal breakpoint (`web/src/lib/docs-context.tsx`, `web/src/components/docs/docs-dock.tsx`):**
   - `DOCS_MODAL_QUERY` rises from `"(max-width: 1023px)"` to `"(max-width: 1279px)"` (`xl:grid`) so desktop split panes (`240px` sidebar + `480px` workspace floor + `1px` resizer + `360px` docs floor = `1081px <= 1280px`) never clip at `1024px`.
   - On `xl+`, `DocsDock` docks on the **right** of the workspace (`[Workspace] | 1px Resizer | [Docs]`, `border-l`, `data-theme="light"`, storage key `"ge.docs.right.width"`), marks the sidebar and mobile header `inert` when modal, and restores focus to `[data-docs-trigger]`, `[data-user-menu-trigger]`, or `[data-mobile-nav-trigger]`.

## Alternatives Considered

- **Keeping a global top navbar beside the `/tasks` left rail:** rejected because it caused double- and triple-nested navigation bars and kept `/settings` overflowing horizontally across 16+ tabs.
- **Pinning Balance directly above the user row in the sidebar footer:** revised per user approval on `ASK-2047-PLAN` so Balance sits inside the user profile popover via `EXTRA_USER_MENU_HEADER_SLOTS` instead of staying front-and-center.
