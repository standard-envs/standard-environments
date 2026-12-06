"use client";

import { useState } from "react";

import { PageSizeSelect } from "@/components/page-size-select";
import { Button } from "@/components/ui/button";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroApiKeyRuns } from "@/lib/zero-reads";
import { formatUsd, formatViewerDate } from "@/lib/utils";

/** A measured total, with incomplete coverage distinguished from unknown and zero. */
function usage(value: number, known: number, calls: number, money = false): string {
  if (known === 0) return "Unknown";
  const shown = money ? formatUsd(value) : value.toLocaleString();
  return known < calls ? `${shown} known (${known}/${calls} calls)` : shown;
}

/** The expanded key's live stored runs, with only the current page mounted. */
export function ApiKeyRuns({ prefix }: { prefix: string }) {
  const answer = useZeroApiKeyRuns(prefix, true);
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(50);
  if (answer === ZERO_PENDING) return <p role="status" className="text-muted">Loading runs…</p>;
  if (!answer || !("runs" in answer)) return <p role="status" className="text-warn">Runs unavailable.</p>;
  const rows = answer.runs;
  const current = Math.min(page, Math.max(0, Math.ceil(rows.length / pageSize) - 1));
  if (current !== page) setPage(current);
  if (rows.length === 0) return <p className="text-faint">No runs recorded.</p>;
  const start = current * pageSize;
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full text-left text-[11.5px]">
          <thead className="text-faint"><tr>
            {["Run", "Calls", "Input tokens", "Output tokens", "Cache read tokens", "Cache write tokens", "Cost", "Started", "Ended"].map((heading) => <th key={heading} className="whitespace-nowrap px-2 py-1 font-medium">{heading}</th>)}
          </tr></thead>
          <tbody className="divide-y divide-border">
            {rows.slice(start, start + pageSize).map((run) => (
              <tr key={run.runId}>
                <td className="px-2 py-2 font-mono"><span className="block max-w-64 truncate" title={run.hasSession ? run.runId : undefined}>{run.hasSession ? run.runId : "No session"}</span></td>
                <td className="px-2 py-2">{run.callCount.toLocaleString()}</td>
                <td className="px-2 py-2">{usage(run.promptTokens, run.promptTokensKnown, run.callCount)}</td>
                <td className="px-2 py-2">{usage(run.completionTokens, run.completionTokensKnown, run.callCount)}</td>
                <td className="px-2 py-2">{usage(run.cacheReadTokens, run.cacheReadTokensKnown, run.callCount)}</td>
                <td className="px-2 py-2">{usage(run.cacheWriteTokens, run.cacheWriteTokensKnown, run.callCount)}</td>
                <td className="whitespace-nowrap px-2 py-2">{usage(run.costUsd, run.costUsdKnown, run.callCount, true)}</td>
                <td className="whitespace-nowrap px-2 py-2">{run.startedAt == null ? "—" : formatViewerDate(new Date(run.startedAt).toISOString())}</td>
                <td className="whitespace-nowrap px-2 py-2">{run.endedAt == null ? "—" : formatViewerDate(new Date(run.endedAt).toISOString())}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <nav aria-label="API key run pages" className="flex flex-wrap items-center justify-end gap-2 text-faint">
        <span>{start + 1}–{Math.min(start + pageSize, rows.length)} of {rows.length}</span>
        <PageSizeSelect value={pageSize} onChange={(size) => { setPageSize(size); setPage(0); }} />
        <Button size="sm" disabled={current === 0} onClick={() => setPage(current - 1)}>Previous page</Button>
        <Button size="sm" disabled={start + pageSize >= rows.length} onClick={() => setPage(current + 1)}>Next page</Button>
      </nav>
    </div>
  );
}
