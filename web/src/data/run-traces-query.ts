import type { QueryClient } from "@tanstack/react-query";
import type { MetricsReport } from "./observability";
import { loadRunTraces } from "./run-observability";

/** Whether *report* holds a trace read that failed. */
const hasFailedRead = (report: MetricsReport | undefined) => !!report?.executions.some((entry) => entry.trace_failed);

/** Share the complete trace query by run/revision; keep progressive chart reports on a separate cache key. */
export function runTracesQuery(userId: string | null, runId: string, revision: string | number | undefined, report: MetricsReport, client?: QueryClient) {
  const queryKey = ["observability-traces", userId, runId, revision ?? report];
  return { queryKey, progressKey: [...queryKey, "progress"],
    // An answer with a failed read is stale at once, and the next ask starts from it to read only those.
    staleTime: (query: { state: { data?: MetricsReport } }) => (hasFailedRead(query.state.data) ? 0 : 300_000),
    queryFn: ({ signal, client: cache }: { signal: AbortSignal; client: QueryClient }) => {
      const kept = cache.getQueryData<MetricsReport>(queryKey);
      return loadRunTraces(hasFailedRead(kept) ? kept! : report, signal, (partial) => client?.setQueryData([...queryKey, "progress"], partial));
    } };
}
