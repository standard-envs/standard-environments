"use client";

import { useQuery } from "@tanstack/react-query";
import { fetchJobLogs } from "@/data/client";
import { useIdentity } from "@/lib/identity";

const UNAVAILABLE_COPY = {
  withheld:
    "Subscription-run logs are withheld until capture-time credential redaction is available.",
  pending: "Waiting for the first log lines; this refreshes every 5 seconds.",
  too_large: "This log exceeds the 32 MiB preview limit.",
  missing: "No retained log for this phase yet.",
  unavailable: "This phase’s retained log could not be read.",
} as const;

/**
 * Execution logs for one job. While the job runs, a `streaming` log is read
 * as it grows (the docker lane's `harbor.log`, or the tail the worker pulled
 * from a Batch VM) and refreshed on the poll; a terminal job shows the
 * retained log once and stops polling (414 layer 4).
 */
export function JobLogs({ jobId, terminal }: { jobId: string; terminal: boolean }) {
  const { identity } = useIdentity();
  const logs = useQuery({
    queryKey: ["job-logs", identity.userId, jobId, terminal],
    queryFn: () => fetchJobLogs(jobId),
    refetchInterval: terminal ? false : 5000,
  });
  return (
    <section className="mt-4" aria-label="Execution logs">
      <h2 className="text-sm font-medium">Execution logs</h2>
      {logs.isPending ? <p>Loading retained logs…</p> : null}
      {logs.isError ? <p role="alert">Could not load execution logs.</p> : null}
      {!logs.isError && logs.data?.length === 0 ? <p>No retained logs are available yet.</p> : null}
      {!logs.isError && logs.data?.map((log) => (
        <div key={log.phase} className="mt-3">
          <h3 className="flex items-center gap-2 text-xs text-muted">
            <span>{log.phase} / {log.path}</span>
            {log.streaming ? (
              <span className="inline-flex items-center gap-1.5 font-mono text-[10.5px] uppercase tracking-wide text-accent">
                <span className="pulse-dot h-1.5 w-1.5 rounded-full bg-accent" />
                streaming
              </span>
            ) : null}
          </h3>
          {log.status === "available" ? (
            <>
              {log.truncated ? <p>Showing the last 256 KiB of this log.</p> : null}
              <pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded border border-border bg-panel p-3 text-xs">
                {log.content || "Log is empty."}
              </pre>
            </>
          ) : (
            <p>{UNAVAILABLE_COPY[log.status]}</p>
          )}
        </div>
      ))}
      <button type="button" className="mt-3 text-xs underline"
        onClick={() => void logs.refetch()} disabled={logs.isFetching}>Refresh logs</button>
    </section>
  );
}
