import type { ModuleCapabilities } from "@/modules/types";
import type { Identity } from "@/contracts";
import {
  TASKS_SECTIONS,
  isCoreTasksSection,
  tasksSectionFrom,
  type TasksSection,
  type TasksSectionMeta,
} from "@/app/(app)/tasks/tasks-sections";
import {
  REFINEMENTS_PLAN_SOURCE,
  isWorkflowRoundPath,
} from "@/app/(app)/tasks/workflows/workflow-addresses";
import { EXTRA_NAV_ITEMS } from "@/lib/nav-extensions";

/**
 * ONE route tree (SPEC §6.2). No role segments, no second copy of a page for
 * a second role — a capability predicate decides what renders in the nav and
 * what a route allows.
 */
export interface NavItem {
  href: string;
  label: string;
  visible: (identity: Identity, capabilities: ModuleCapabilities) => boolean;
}

/** Always show a route available to every signed-in role. */
const always = () => true;

export const CORE_NAV: readonly NavItem[] = [
  {
    // The benchmark hierarchy: domains/categories -> benchmarks -> tasks -> runs -> traces.
    href: "/benchmarks",
    label: "Benchmarks",
    visible: always,
  },
  { href: "/harnesses", label: "Harnesses", visible: always },
  { href: "/mcp", label: "MCP", visible: always },
  { href: "/campaigns", label: "Campaigns", visible: always },
  {
    // Kept, and never shown (#2475). RouteStub reads this row, and a missing
    // row would open /review to every identity.
    href: "/review",
    label: "Review",
    visible: () => false,
  },
  {
    href: "/settings",
    label: "Settings",
    // Visible to every identity, including `lab`, so everyone can manage credentials.
    visible: always,
  },
];

/** Append private top-level navigation items after core entries without mutating defaults. */
export function composeNav(
  extra: readonly NavItem[],
  base: readonly NavItem[] = CORE_NAV,
): readonly NavItem[] {
  const items = new Map<string, NavItem>();
  for (const item of base) items.set(item.href, item);
  const core = new Set(items.keys());
  for (const item of extra) {
    if (core.has(item.href)) continue;
    const prior = items.get(item.href);
    if (!prior) items.set(item.href, item);
    else if (prior.visible !== item.visible) {
      items.set(item.href, {
        ...prior,
        /** A repeated extension route must satisfy every visibility predicate. */
        visible: (identity, capabilities) => prior.visible(identity, capabilities) && item.visible(identity, capabilities),
      });
    }
  }
  return [...items.values()];
}

/** Active build navigation list used by the shell, command palette, and route stubs. */
export const NAV: readonly NavItem[] = composeNav(EXTRA_NAV_ITEMS);

/** Filter navigation entries to those visible for the active identity and capabilities. */
export function visibleNav(
  identity: Identity,
  capabilities: ModuleCapabilities,
  items: readonly NavItem[] = NAV,
): readonly NavItem[] {
  return items.filter(/** Evaluate each nav entry's visibility predicate. */ (item) => item.visible(identity, capabilities));
}

/** Select Refinements only for a round plan opened with the single Refinements marker. */
export function activeWorkflowsSection(pathname: string, fromValues: readonly string[]): TasksSection {
  return isWorkflowRoundPath(pathname) && fromValues.length === 1 && fromValues[0] === REFINEMENTS_PLAN_SOURCE
    ? "refinements"
    : "workflows";
}

/** Resolve which `/tasks` workspace section and optional tab are active for *pathname*. */
export function activeTasksTarget(
  pathname: string,
  searchParams: URLSearchParams,
  sections: readonly TasksSectionMeta[] = TASKS_SECTIONS,
): { section: string; tab: string | null } | null {
  if (pathname === "/tasks") {
    const requested = searchParams.get("section") ?? undefined;
    const section = sections.find(/** Match an explicit registered section id. */ (item) => item.id === requested)?.id
      ?? tasksSectionFrom(requested);
    return { section, tab: searchParams.get("tab") };
  }
  if (!pathname.startsWith("/tasks/")) return null;
  if (pathname === "/tasks/build" || pathname.startsWith("/tasks/build/")) {
    return { section: "benchmarks", tab: null };
  }
  if (pathname === "/tasks/evals" || pathname.startsWith("/tasks/evals/")) {
    return { section: "evals", tab: null };
  }
  if (pathname === "/tasks/eval-library" || pathname.startsWith("/tasks/eval-library/")) {
    return { section: "eval-library", tab: null };
  }
  if (pathname === "/tasks/workflows" || pathname.startsWith("/tasks/workflows/")) {
    return { section: activeWorkflowsSection(pathname, searchParams.getAll("from")), tab: null };
  }
  // Collected admin refinement-session pages render WorkflowRunView, so highlight Workflows.
  if (
    pathname === "/tasks/traces"
    || pathname.startsWith("/tasks/traces/")
    || pathname === "/tasks/refinement-sessions"
    || pathname.startsWith("/tasks/refinement-sessions/")
  ) {
    return { section: "workflows", tab: null };
  }
  for (const extra of sections) {
    if (isCoreTasksSection(extra.id)) continue;
    const prefix = `/tasks/${extra.id}`;
    if (pathname === prefix || pathname.startsWith(`${prefix}/`)) {
      return { section: extra.id, tab: null };
    }
  }
  return { section: "tasks", tab: null };
}

/** Pick the active child link inside a deployment sidebar section for *activeTab*. */
export function activeTasksChildId(section: TasksSectionMeta, activeTab: string | null): string | null {
  const children = section.children;
  if (!children?.length) return null;
  if (activeTab) {
    const matched = children.find(/** Match the child owning the requested tab query. */ (child) => child.tab === activeTab);
    if (matched) return matched.id;
  }
  const fallback = children.find(/** Fall back to the default child without a tab query. */ (child) => !child.tab);
  return fallback?.id ?? children[0]!.id;
}

/** Check whether an Explore or extension top-level route matches *pathname*. */
export function isNavHrefActive(href: string, pathname: string): boolean {
  if (pathname === href || pathname.startsWith(`${href}/`)) return true;
  if (href === "/benchmarks") {
    return pathname === "/bench" || pathname.startsWith("/bench/") || pathname === "/trials" || pathname.startsWith("/trials/");
  }
  return false;
}
