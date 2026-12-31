export const BENCHMARK_TASK_SEARCH_PATH = "/benchmarks/tasks";

/** Every view a private benchmark page offers; Prompts and Task QA show only when the reader has them. */
export const CUSTOM_BENCHMARK_VIEWS = ["tasks", "leaderboard", "runs", "analyze", "scores", "prompts", "qa"] as const;

/** A benchmark page's tab: its tasks, the runs over them, their scores, or its prompts. */
export type BenchmarkView = (typeof CUSTOM_BENCHMARK_VIEWS)[number];

/** The views a publication's page offers. */
export const CATALOG_BENCHMARK_VIEWS: readonly BenchmarkView[] = ["tasks", "leaderboard", "runs", "analyze"];

/** The view a `?view=` value names among *views*, else Tasks; the server page and its client both read it. */
export function viewFrom(raw: string | null | undefined, views: readonly BenchmarkView[]): BenchmarkView {
  return views.find((view) => view === raw) ?? "tasks";
}

/** Identify benchmark detail routes shared by the viewer boundary and docs hosts. */
export function benchmarkDetailKind(pathname: string): "custom" | "library" | undefined {
  const detail = /^\/benchmarks\/(?:custom\/([^/]+)|([^/]+))\/?$/.exec(pathname);
  if (detail?.[1]) return "custom";
  const id = detail?.[2];
  if (id && id !== "custom" && id !== "analyses" && id !== "tasks") return "library";
}
