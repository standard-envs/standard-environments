import { DERIVED_CORPUS_ID } from "@/data/dataset-client";

/** Every view a private benchmark page offers; Prompts and Task QA show only when the reader has them. */
export const CUSTOM_BENCHMARK_VIEWS = ["tasks", "leaderboard", "runs", "analyze", "scores", "prompts", "qa"] as const;

/** A benchmark page's tab: its tasks, the runs over them, their scores, or its prompts. */
export type BenchmarkView = (typeof CUSTOM_BENCHMARK_VIEWS)[number];

/** The views a publication's page offers. */
export const CATALOG_BENCHMARK_VIEWS: readonly BenchmarkView[] = ["tasks", "leaderboard", "runs", "analyze"];

/** The views the derived corpus's page offers: its leaderboard read has no board to answer with. */
const DERIVED_CORPUS_VIEWS = CATALOG_BENCHMARK_VIEWS.filter((view) => view !== "leaderboard");

/** The views the page for catalog benchmark *datasetId* offers; the server page and its client both read them. */
export function catalogViews(datasetId: string): readonly BenchmarkView[] {
  return datasetId === DERIVED_CORPUS_ID ? DERIVED_CORPUS_VIEWS : CATALOG_BENCHMARK_VIEWS;
}

/** The view a `?view=` value names among *views*, else Tasks; the server page and its client both read it. */
export function viewFrom(raw: string | null | undefined, views: readonly BenchmarkView[]): BenchmarkView {
  return views.find((view) => view === raw) ?? "tasks";
}
