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
  { key: "task-qa", label: "Task QA conversation", href: "/tasks", slug: "task-qa" },
  { key: "run-agent", label: "Run setup: Agent", href: "/benchmarks", slug: "starting-runs" },
  { key: "run-grading", label: "Run setup: Grading", href: "/benchmarks", slug: "starting-runs" },
  { key: "run-execution", label: "Run setup: Execution", href: "/benchmarks", slug: "starting-runs" },
] as const;

/** The nearest registered route family, including its detail pages. */
export function docsRouteTarget(pathname: string) {
  return DOCS_TARGETS.find((target) => pathname === target.href || pathname.startsWith(`${target.href}/`));
}
