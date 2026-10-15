import type { QueryClient } from "@tanstack/react-query";
import type { MetricsReport } from "./observability";
import { loadRunTraces } from "./run-observability";

/** Share the complete trace query by run/revision; keep progressive chart reports on a separate cache key. */
export function runTracesQuery(userId: string | null, runId: string, revision: string | number | undefined, report: MetricsReport, client?: QueryClient) {
  const queryKey = ["observability-traces", userId, runId, revision ?? report];
  return { queryKey, progressKey: [...queryKey, "progress"], staleTime: 300_000,
    queryFn: ({ signal }: { signal: AbortSignal }) => loadRunTraces(report, signal, (partial) => client?.setQueryData([...queryKey, "progress"], partial)) };
}
