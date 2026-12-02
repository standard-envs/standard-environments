import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import { CATALOG_BENCHMARK_VIEWS, type BenchmarkView } from "@/lib/benchmark-views";

/** The views the derived corpus's page offers: its leaderboard read has no board to answer with. */
const DERIVED_CORPUS_VIEWS = CATALOG_BENCHMARK_VIEWS.filter((view) => view !== "leaderboard");

/** The views the page for catalog benchmark *datasetId* offers; the server page and its client both read them. */
export function catalogViews(datasetId: string): readonly BenchmarkView[] {
  return datasetId === DERIVED_CORPUS_ID ? DERIVED_CORPUS_VIEWS : CATALOG_BENCHMARK_VIEWS;
}
