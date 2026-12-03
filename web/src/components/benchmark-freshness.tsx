import type { UseQueryResult } from "@tanstack/react-query";

import { ResultLine } from "@/components/result-line";

/** Keep cached results usable while a background refresh runs or fails; a `count` leads the line. */
export function BenchmarkFreshness({ query, count }: { query: Pick<UseQueryResult, "dataUpdatedAt" | "isFetching" | "error" | "refetch">; count?: string }) {
  return <ResultLine count={count}>
    {query.dataUpdatedAt > 0 && <span>Updated {new Date(query.dataUpdatedAt).toLocaleTimeString()}</span>}
    {query.isFetching && <span role="status">Refreshing…</span>}
    {query.error && <span role="alert">{query.error.message} Showing saved results.</span>}
    <button className="text-accent" disabled={query.isFetching} onClick={() => void query.refetch()}>Refresh now</button>
  </ResultLine>;
}
