import type { UseQueryResult } from "@tanstack/react-query";

/** Keep cached results usable while a background refresh runs or fails. */
export function BenchmarkFreshness({ query }: { query: Pick<UseQueryResult, "dataUpdatedAt" | "isFetching" | "error" | "refetch"> }) {
  return <div className="my-2 flex flex-wrap items-center gap-3 text-xs text-muted">
    {query.dataUpdatedAt > 0 && <span>Updated {new Date(query.dataUpdatedAt).toLocaleTimeString()}</span>}
    {query.isFetching && <span role="status">Refreshing…</span>}
    {query.error && <span role="alert">{query.error.message} Showing saved results.</span>}
    <button className="text-accent" disabled={query.isFetching} onClick={() => void query.refetch()}>Refresh now</button>
  </div>;
}
