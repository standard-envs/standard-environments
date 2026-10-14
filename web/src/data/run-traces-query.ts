import type { MetricsReport } from "./observability";
import { loadRunTraces } from "./run-observability";

/** A run's trace-enriched report as one cached query: the dashboard and the export share it per run and revision. */
export function runTracesQuery(userId: string | null, runId: string, revision: string | number | undefined, report: MetricsReport) {
  return { queryKey: ["observability-traces", userId, runId, revision ?? report], staleTime: 300_000,
    queryFn: ({ signal }: { signal: AbortSignal }) => loadRunTraces(report, signal) };
}
