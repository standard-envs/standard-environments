import type { DocsTargetKey } from "@/lib/docs-targets";

import type { SettingsAudience } from "../settings/settings-sections";
import { EXTRA_TASKS_SECTIONS } from "./tasks-extensions";

/** Server-safe metadata for one child destination nested under a deployment sidebar section. */
export interface TasksSectionChildMeta {
  readonly id: string;
  readonly label: string;
  readonly tab?: string;
  readonly href: string;
  readonly docsFollowTarget?: DocsTargetKey;
}

/** Server-safe metadata for one workspace sidebar section; `audience` only hides UI.
 * The API behind a section enforces access, not `audience`. */
export interface TasksSectionMeta {
  readonly id: string;
  readonly label: string;
  readonly audience?: SettingsAudience;
  readonly docsFollowTarget?: DocsTargetKey;
  /** Give the section the whole pane, uncapped and at least its height, for a canvas. */
  readonly fullHeight?: boolean;
  readonly pathPrefixes?: readonly string[];
  readonly children?: readonly TasksSectionChildMeta[];
}

/** Core workspace sidebar sections, one row each. */
export const CORE_TASKS_SECTIONS = [
  { id: "benchmarks", label: "My benchmarks", pathPrefixes: ["/tasks/build"] },
  { id: "tasks", label: "Tasks" },
  { id: "evals", label: "Evals" },
  { id: "eval-library", label: "Eval library" },
  { id: "edd", label: "EDD", fullHeight: true },
  { id: "eval-planner", label: "Eval planner", fullHeight: true },
  { id: "workflows", label: "Workflows", pathPrefixes: ["/tasks/workflows", "/tasks/traces", "/tasks/refinement-sessions"] },
  { id: "refinements", label: "Refinements" },
] as const satisfies readonly TasksSectionMeta[];

export type CoreTasksSection = (typeof CORE_TASKS_SECTIONS)[number]["id"];

/** Docs follow targets for core workspace sidebar links. */
export const CORE_TASKS_FOLLOW_TARGETS: Readonly<Record<CoreTasksSection, DocsTargetKey>> = {
  benchmarks: "tasks-custom-benchmarks",
  tasks: "tasks-table",
  evals: "tasks-evals",
  "eval-library": "tasks-eval-library",
  edd: "tasks-edd",
  "eval-planner": "tasks-eval-planner",
  workflows: "tasks-agent-traces",
  refinements: "tasks-refinements",
};

/** Append extra Hub sections after core sections, throwing on any duplicate id. */
export function composeTasksSections<
  const Extra extends readonly TasksSectionMeta[],
  const Core extends readonly TasksSectionMeta[] = typeof CORE_TASKS_SECTIONS,
>(
  extra: Extra,
  core: Core = CORE_TASKS_SECTIONS as unknown as Core,
): readonly (TasksSectionMeta & { readonly id: Core[number]["id"] | Extra[number]["id"] })[] {
  const seen = new Set<string>();
  for (const section of [...core, ...extra]) {
    if (seen.has(section.id)) {
      throw new Error(`Duplicate tasks section id: ${section.id}`);
    }
    seen.add(section.id);
  }
  return [...core, ...extra];
}

/** Return whether *section* is one of the core Hub sections. */
export function isCoreTasksSection(section: string): section is CoreTasksSection {
  return CORE_TASKS_SECTIONS.some(/** Match a core section id. */ (item) => item.id === section);
}

/** Ordered sidebar sections on `/tasks`, composed from core and build-time extensions. */
export const TASKS_SECTIONS = composeTasksSections(EXTRA_TASKS_SECTIONS);

export type TasksSection = (typeof TASKS_SECTIONS)[number]["id"];
export const DEFAULT_TASKS_SECTION: CoreTasksSection = "benchmarks";

/** Verify 1:1 parity between non-core sections and extension body renderers. */
export function verifyTasksSectionBodies(
  sections: readonly TasksSectionMeta[],
  bodies: Partial<Record<string, unknown>>,
  core: readonly TasksSectionMeta[] = CORE_TASKS_SECTIONS,
): void {
  const coreIds = new Set(core.map(/** Extract core section id. */ (section) => section.id));
  const extraIds = new Set<string>();
  for (const section of sections) {
    if (coreIds.has(section.id)) continue;
    extraIds.add(section.id);
    if (!Object.hasOwn(bodies, section.id) || typeof bodies[section.id] !== "function") {
      throw new Error(`Missing tasks section body: ${section.id}`);
    }
  }
  for (const id of Object.keys(bodies)) {
    if (!extraIds.has(id)) {
      throw new Error(`Unexpected tasks section body: ${id}`);
    }
  }
}

/** Server-safe metadata describing one sub-tab inside the My benchmarks category view. */
export interface BenchmarksTabMeta {
  readonly id: BenchmarksTab;
  readonly label: string;
}

/** Ordered sub-tabs inside the My benchmarks category view. */
export const BENCHMARK_SUBTABS = [
  { id: "mine", label: "My benchmarks" },
  { id: "shared", label: "Shared with me" },
  { id: "organization", label: "My organization" },
] as const;

export type BenchmarksTab = (typeof BENCHMARK_SUBTABS)[number]["id"];
export const DEFAULT_BENCHMARKS_TAB: BenchmarksTab = "mine";

/** Server-safe metadata describing one sub-tab inside the Tasks category view. */
export interface TasksTabMeta {
  readonly id: TasksTab;
  readonly label: string;
}

/** Ordered sub-tabs inside the Tasks category view. */
export const TASKS_SUBTABS = [
  { id: "tasks", label: "Tasks" },
  { id: "drafts", label: "Drafts" },
  { id: "forks", label: "Forks" },
  { id: "organization", label: "My organization" },
] as const;

export type TasksTab = (typeof TASKS_SUBTABS)[number]["id"];
export const DEFAULT_TASKS_TAB: TasksTab = "tasks";

/** Retired section ids that open a current section, one row each. */
const SECTION_ALIASES = new Map<string | undefined, TasksSection>([
  ["refinement-sessions", "refinements"],
]);

/** Resolve a requested `?section=` query parameter to a registered Hub section id. */
export function tasksSectionFrom(requested: string | undefined): TasksSection {
  const id = SECTION_ALIASES.get(requested) ?? requested;
  return (
    TASKS_SECTIONS.find(/** Match a registered section id. */ (section) => section.id === id)?.id ??
    DEFAULT_TASKS_SECTION
  );
}

/** Resolve a requested `?tab=` query parameter to a registered My benchmarks sub-tab id. */
export function benchmarksTabFrom(requested: string | undefined): BenchmarksTab {
  return (
    BENCHMARK_SUBTABS.find(/** Match a registered benchmarks sub-tab id. */ (tab) => tab.id === requested)?.id ??
    DEFAULT_BENCHMARKS_TAB
  );
}

/** Resolve a requested `?tab=` query parameter to a registered Tasks sub-tab id. */
export function tasksTabFrom(requested: string | undefined): TasksTab {
  return (
    TASKS_SUBTABS.find(/** Match a registered tasks sub-tab id. */ (tab) => tab.id === requested)?.id ??
    DEFAULT_TASKS_TAB
  );
}

/** Return *tab* when valid for *section*, preserving raw tabs on deployment sections. */
function nonDefaultTab(section: TasksSection, tab: string | undefined): string | undefined {
  if (!tab) return undefined;
  if (section === "benchmarks") {
    return tab !== DEFAULT_BENCHMARKS_TAB &&
      BENCHMARK_SUBTABS.some(/** Accept only registered benchmark sub-tab ids. */ (item) => item.id === tab)
      ? tab
      : undefined;
  }
  if (section === "tasks") {
    return tab !== DEFAULT_TASKS_TAB &&
      TASKS_SUBTABS.some(/** Accept only registered tasks sub-tab ids. */ (item) => item.id === tab)
      ? tab
      : undefined;
  }
  return isCoreTasksSection(section) ? undefined : tab;
}

/** Build a canonical `/tasks` route URL for *section* and optional *tab*, omitting defaults. */
export function tasksSectionHref(section: TasksSection, tab?: string): string {
  const params = new URLSearchParams();
  if (section !== DEFAULT_TASKS_SECTION) params.set("section", section);
  const resolvedTab = nonDefaultTab(section, tab);
  if (resolvedTab) params.set("tab", resolvedTab);
  const query = params.toString();
  return query ? `/tasks?${query}` : "/tasks";
}

/** Build the URL for switching *tab* in place while preserving unrelated query parameters such as `docs`. */
export function tasksTabHref(pathname: string, search: string, section: TasksSection, tab: string): string {
  const params = new URLSearchParams(search);
  if (section === DEFAULT_TASKS_SECTION) params.delete("section");
  else params.set("section", section);
  const resolvedTab = nonDefaultTab(section, tab);
  if (resolvedTab) params.set("tab", resolvedTab);
  else params.delete("tab");
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}
