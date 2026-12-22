import { queryOptions } from "@tanstack/react-query";
import { analysesKey, fetchAnalysis, fetchAnalysisFiles, fetchAnalysisLaunchOptions, launchOptionsKey, type AnalysisTarget } from "./analyses-client";
import { loadAnalysisHistory } from "./analysis-history-loader";

/** Whether this caller may launch an analysis, one read for every surface that asks. */
export function launchOptionsQuery(userId: string | undefined, role: string) {
  return queryOptions({
    queryKey: launchOptionsKey(userId, role),
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal),
    staleTime: 60_000,
  });
}

/** Reuse a target's recent history when its row opens the same report. */
export function analysesQuery(userId: string | undefined, target: AnalysisTarget) {
  return queryOptions({
    queryKey: analysesKey(userId, target),
    queryFn: ({ client, signal }) => loadAnalysisHistory(client, userId, target, signal),
    staleTime: 5_000,
  });
}

/** Share authorized details briefly; queued runs remain immediately refreshable. */
export function analysisQuery(userId: string | undefined, analysisId: string) {
  return queryOptions({
    queryKey: ["analyses", userId, analysisId] as const,
    queryFn: ({ signal }) => fetchAnalysis(analysisId, signal),
    staleTime: (query) => query.state.data?.status === "queued" ? 0 : 30_000,
  });
}

/** The analysis without its files, for a view that reads them in their own REST read. */
export function analysisSummaryQuery(userId: string | undefined, analysisId: string) {
  return queryOptions({
    queryKey: ["analyses", userId, analysisId, "summary"] as const,
    queryFn: ({ signal }) => fetchAnalysis(analysisId, signal, { withFiles: false }),
    staleTime: (query) => query.state.data?.status === "queued" ? 0 : 30_000,
  });
}

/** An analysis's files from REST, walked a page at a time; *listChange*, the generation the viewer's permission
 *  list last moved to, keys the read, so an answer asked for under an older list is never the one shown. */
export function analysisFilesQuery(userId: string | undefined, analysisId: string, listChange = 0) {
  return queryOptions({
    queryKey: ["analyses", userId, analysisId, "files", listChange] as const,
    queryFn: ({ signal }) => fetchAnalysisFiles(analysisId, signal),
    staleTime: 30_000,
  });
}
