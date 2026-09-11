"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchJobLogs } from "@/data/client";
import { useIdentity } from "@/lib/identity";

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
      {logs.data?.length === 0 ? <p>No retained logs are available yet.</p> : null}
      {logs.data?.map((log) => (
        <div key={log.phase} className="mt-3">
          <h3 className="text-xs text-muted">{log.phase} / {log.path}</h3>
          {log.status === "available" ? (
            <>
              {log.truncated ? <p>Showing the last 256 KiB of this log.</p> : null}
              <pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded border border-border bg-panel p-3 text-xs">
                {log.content || "Log is empty."}
              </pre>
            </>
          ) : <p>{log.status === "withheld" ? "Subscription-run logs are withheld until capture-time credential redaction is available." : log.status === "pending" ? "Local execution logs will be available after this run finishes." : log.status === "too_large" ? "This log exceeds the 32 MiB preview limit." : log.status === "missing" ? "No retained log for this phase yet." : "This phase’s retained log could not be read."}</p>}
        </div>
      ))}
      <button type="button" className="mt-3 text-xs underline"
        onClick={() => void logs.refetch()} disabled={logs.isFetching}>Refresh logs</button>
    </section>
  );
}

export function JobLogsDisclosure(props: { jobId: string; terminal: boolean; initiallyOpen?: boolean }) {
  const [open, setOpen] = useState(props.initiallyOpen ?? false);
  return (
    <details open={open} className="shrink-0 border-b border-border p-3" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-xs">Execution logs</summary>
      {open ? <div className="max-h-96 overflow-y-auto"><JobLogs {...props} /></div> : null}
    </details>
  );
}
