import { QueryCache, QueryClient, type Query } from "@tanstack/react-query";

/** A read the server refuses with 403 drops its query's cached rows, so a viewer who lost access
 *  sees the failure view; a 401, a 5xx or a network failure keeps them until the next read. */
function dropRefusedRows(error: Error, query: Query<unknown, unknown, unknown>): void {
  if ((error as { status?: unknown }).status === 403 && query.state.data !== undefined) {
    query.setState({ data: undefined, dataUpdatedAt: 0 });
  }
}

/** The tab's one query client: every page's reads share its cache and these defaults. */
export function createQueryClient(): QueryClient {
  return new QueryClient({
    queryCache: new QueryCache({ onError: dropRefusedRows }),
    defaultOptions: {
      queries: { staleTime: 30_000, refetchOnWindowFocus: false, retry: 1 },
    },
  });
}
