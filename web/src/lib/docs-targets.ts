const RUN_SETUP_NOTICE = "Choose a task and open its run setup to see this control.";
const RUN_SETUP_EXCLUDED = [/^\/tasks\/drafts\/[^/]+\/compare(?:\/|$)/];

/** The shared destinations documentation may reveal, never operational actions. */
export const DOCS_TARGETS = [
  { key: "benchmarks", label: "Benchmark library", href: "/benchmarks", slug: "benchmarks" },
  { key: "tasks", label: "Tasks", href: "/tasks", slug: "tasks-and-harnesses" },
  { key: "harnesses", label: "Harness library", href: "/harnesses", slug: "tasks-and-harnesses" },
  { key: "runs", label: "Runs and results", href: "/runs", slug: "results" },
  { key: "campaigns", label: "Campaigns", href: "/campaigns", slug: "benchmarks" },
  { key: "settings", label: "Credentials and settings", href: "/settings", slug: "credentials" },
  { key: "review", label: "Human review", href: "/review", slug: "results" },
  { key: "registry", label: "Registry", href: "/registry", slug: "getting-started" },
  { key: "task-qa", label: "Task QA conversation", href: "/benchmarks", hostExactPaths: ["/benchmarks"], hostPaths: ["/benchmarks/custom"], slug: "task-qa", contextNotice: "Choose a custom benchmark and open its Task QA conversation to see this control." },
  { key: "run-agent", label: "Run setup: Agent", href: "/tasks", hostPaths: ["/tasks"], excludedPaths: ["/tasks/build"], excludedPathPatterns: RUN_SETUP_EXCLUDED, slug: "starting-runs", contextNotice: RUN_SETUP_NOTICE },
  { key: "run-grading", label: "Run setup: Grading", href: "/tasks", hostPaths: ["/tasks"], excludedPaths: ["/tasks/build"], excludedPathPatterns: RUN_SETUP_EXCLUDED, slug: "starting-runs", contextNotice: RUN_SETUP_NOTICE },
  { key: "run-execution", label: "Run setup: Execution", href: "/tasks", hostPaths: ["/tasks"], excludedPaths: ["/tasks/build"], excludedPathPatterns: RUN_SETUP_EXCLUDED, slug: "starting-runs", contextNotice: RUN_SETUP_NOTICE },
] as const;

export type DocsTargetKey = (typeof DOCS_TARGETS)[number]["key"];

/** The nearest registered route family, including its detail pages. */
export function docsRouteTarget(pathname: string) {
  return DOCS_TARGETS.find(/** Match the route or one of its detail pages. */ (target) => pathname === target.href || pathname.startsWith(`${target.href}/`));
}

/** Routes where a contextual control may be mounted, independent of its fallback. */
export function docsTargetHostsPath(key: string, pathname: string): boolean {
  const target = DOCS_TARGETS.find(/** Match the registered target key. */ (item) => item.key === key);
  if (!target) return false;
  const excluded: readonly string[] = "excludedPaths" in target ? target.excludedPaths : [];
  if (excluded.some(/** Reject paths outside this target’s host family. */ (path) => pathname === path || pathname.startsWith(`${path}/`))) return false;
  const patterns: readonly RegExp[] = "excludedPathPatterns" in target ? target.excludedPathPatterns : [];
  if (patterns.some(/** Reject route families excluded from this target. */ (pattern) => pattern.test(pathname))) return false;
  const exact: readonly string[] = "hostExactPaths" in target ? target.hostExactPaths : [];
  const paths: readonly string[] = "hostPaths" in target ? target.hostPaths : [target.href];
  return exact.includes(pathname) || paths.some(/** Match a host route and its detail pages. */ (path) => pathname === path || pathname.startsWith(`${path}/`));
}
