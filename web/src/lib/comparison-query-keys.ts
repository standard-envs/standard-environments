import type { AnalysisTarget } from "@/data/analyses-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import type { FacetFilters } from "@/lib/leaderboard-facets";

type ReportDimensions = {
  picked: string | undefined;
  trialIds: string | undefined;
  freshAfter: number;
  liveRevision: string | null | undefined;
  comparisonScope: string;
};
type PageDimensions = {
  groupId: string | null;
  partitionId: string | null;
  revision: string | null;
  offset: number;
  sort: string;
  freshAfter: number;
  filters?: FacetFilters;
};

/** Keep report evidence and authorization dimensions named for structural cache matching. */
export function analyzeReportKey(viewerId: string, target: AnalysisTarget | string, workspace: string, dimensions: Partial<ReportDimensions>) {
  return ["analyze-metrics", viewerId, target, workspace, dimensions] as const;
}

/** Keep the shared invalidation prefix while matching page placeholders by named comparison scope. */
export function leaderboardPageKey(viewerId: string, benchmarkId: string, dimensions: Partial<PageDimensions>) {
  return [...customBenchmarkKeys.leaderboard(viewerId, benchmarkId), dimensions] as const;
}
