"use client";

import { Button } from "@/components/ui/button";
import { type GatewayCallRecord } from "@/data/api-keys-client";
import { useApiKeyRunCalls } from "@/data/api-keys-hooks";
import { formatDuration, formatUsd, formatViewerTimestamp } from "@/lib/utils";

/** Distinct semantic color for each gateway call status. */
function statusClass(status: string): string {
  if (status === "success") return "text-ok";
  if (status === "failure") return "text-err";
  return "text-warn";
}

/** Status text, including the recorded error code on non-success calls when present. */
function statusLabel(call: GatewayCallRecord): string {
  return call.errorCode ? `${call.status} (${call.errorCode})` : call.status;
}

/** First-token delay when both timestamps exist and are ordered; dash otherwise. */
function formatTtft(call: GatewayCallRecord): string {
  if (!call.startedAt || !call.firstTokenAt) return "—";
  const delay = Date.parse(call.firstTokenAt) - Date.parse(call.startedAt);
  return Number.isFinite(delay) && delay >= 0 ? formatDuration(delay) : "—";
}

/** Integer token count or dash when not recorded. */
function formatTokens(value: number | null): string {
  return value == null ? "—" : value.toLocaleString();
}

/** One run's indexed calls in `(created_at, object_name)` order, updated by `gateway_calls` live wakes. */
export function ApiKeyRunCalls({ userId, prefix, runId }: { userId: string; prefix: string; runId: string }) {
  const query = useApiKeyRunCalls(userId, prefix, runId, true);
  if (query.isLoading) return <p role="status" className="text-muted">Loading calls…</p>;
  const errorMessage = query.error
    ? (query.error instanceof Error ? query.error.message : "Failed to load calls.")
    : null;
  if (errorMessage && !query.data) {
    return <p role="alert" className="font-mono text-[11px] text-err">{errorMessage}</p>;
  }
  const seen = new Set<string>();
  const calls: GatewayCallRecord[] = [];
  for (const page of query.data?.pages ?? []) {
    for (const item of page.items) {
      if (seen.has(item.callId)) continue;
      seen.add(item.callId);
      calls.push(item);
    }
  }
  if (calls.length === 0) return <p className="text-faint">No calls recorded.</p>;
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full text-left text-[11.5px]">
          <thead className="text-faint">
            <tr>
              {["Model", "Status", "Input tokens", "Output tokens", "Cache read tokens", "Cache write tokens", "Cost", "Started", "TTFT", "Duration"].map(
                (heading) => <th key={heading} className="whitespace-nowrap px-2 py-1 font-medium">{heading}</th>,
              )}
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {calls.map((call) => (
              <tr key={call.callId}>
                <td className="px-2 py-1.5 font-mono">{call.model ?? "—"}</td>
                <td className={`whitespace-nowrap px-2 py-1.5 font-mono ${statusClass(call.status)}`}>{statusLabel(call)}</td>
                <td className="px-2 py-1.5">{formatTokens(call.promptTokens)}</td>
                <td className="px-2 py-1.5">{formatTokens(call.completionTokens)}</td>
                <td className="px-2 py-1.5">{formatTokens(call.cacheReadTokens)}</td>
                <td className="px-2 py-1.5">{formatTokens(call.cacheWriteTokens)}</td>
                <td className="whitespace-nowrap px-2 py-1.5">{call.costUsd == null ? "—" : formatUsd(call.costUsd)}</td>
                <td className="whitespace-nowrap px-2 py-1.5">{call.startedAt == null ? "—" : formatViewerTimestamp(call.startedAt)}</td>
                <td className="whitespace-nowrap px-2 py-1.5">{formatTtft(call)}</td>
                <td className="whitespace-nowrap px-2 py-1.5">{call.durationMs == null ? "—" : formatDuration(call.durationMs)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {errorMessage ? <p role="alert" className="font-mono text-[11px] text-err">{errorMessage}</p> : null}
      {query.hasNextPage ? (
        <div className="flex justify-end">
          <Button size="sm" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>
            {query.isFetchingNextPage ? "Loading…" : "Load more calls"}
          </Button>
        </div>
      ) : null}
    </div>
  );
}
