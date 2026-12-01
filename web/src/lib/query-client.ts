import { QueryCache, QueryClient, type Query } from "@tanstack/react-query";

/** Whether the server refused a read with 403, which means the viewer lost access to it. */
export function refusedAccess(error: unknown): boolean {
  // Review note: a 403 here is never a transient edge refusal. The API sends 403 only to refuse
  // authorization, and nothing in infra/ (no WAF or Cloud Armor policy) answers before it.
  return (error as { status?: unknown } | null)?.status === 403;
}

/** A read the server refuses with 403 drops its query's cached rows, so a viewer who lost access
 *  sees the failure view; a 401, a 5xx or a network failure keeps them until the next read. */
function dropRefusedRows(error: Error, query: Query<unknown, unknown, unknown>): void {
  if (refusedAccess(error) && query.state.data !== undefined) {
    query.setState({ data: undefined, dataUpdatedAt: 0 });
  }
}

/** The tab's one query client: every page's reads share its cache and these defaults. */
export function createQueryClient(): QueryClient {
  return new QueryClient({
    queryCache: new QueryCache({ onError: dropRefusedRows }),
    defaultOptions: {
      queries: {
        staleTime: 30_000,
        refetchOnWindowFocus: false,
        retry: /** One retry, but none after a 403, so a refused read's rows go at once. */ (failureCount, error) =>
          failureCount < 1 && !refusedAccess(error),
      },
    },
  });
}
