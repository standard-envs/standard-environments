import type { UseQueryResult } from "@tanstack/react-query";

import { ResultLine } from "@/components/result-line";

/** Keep cached results usable while a background refresh runs or fails; a `count` leads the line, and `alsoRefresh` reads what the page is drawn beside. */
export function BenchmarkFreshness({ query, count, alsoRefresh }: { query: Pick<UseQueryResult, "dataUpdatedAt" | "isFetching" | "error" | "refetch">; count?: string; alsoRefresh?: () => void }) {
  return <ResultLine count={count}>
    {query.dataUpdatedAt > 0 && <span>Updated {new Date(query.dataUpdatedAt).toLocaleTimeString()}</span>}
    {query.isFetching && <span role="status">Refreshing…</span>}
    {query.error && <span role="alert">{query.error.message} Showing saved results.</span>}
    <button className="text-accent" disabled={query.isFetching} onClick={/** Read the results again, and what they are drawn beside. */ () => { void query.refetch(); alsoRefresh?.(); }}>Refresh now</button>
  </ResultLine>;
}
