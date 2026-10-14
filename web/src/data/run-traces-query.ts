import type { QueryClient } from "@tanstack/react-query";
import type { MetricsReport } from "./observability";
import { loadRunTraces } from "./run-observability";

/** A run's trace-enriched report as one cached query: the dashboard and the export share it per run and revision. */
export function runTracesQuery(userId: string | null, runId: string, revision: string | number | undefined, report: MetricsReport, client?: QueryClient) {
  const queryKey = ["observability-traces", userId, runId, revision ?? report];
  return { queryKey, progressKey: [...queryKey, "progress"], staleTime: 300_000,
    queryFn: ({ signal }: { signal: AbortSignal }) => loadRunTraces(report, signal, (partial) => client?.setQueryData([...queryKey, "progress"], partial)) };
}
