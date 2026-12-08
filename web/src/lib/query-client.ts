import { QueryCache, QueryClient, type Query } from "@tanstack/react-query";

/** Whether the server refused a read with 403, which means the viewer lost access to it. */
export function refusedAccess(error: unknown): boolean {
  // Review note: a 403 here is never a transient edge refusal. The API sends 403 only to refuse
  // authorization, and nothing in infra/ (no WAF or Cloud Armor policy) answers before it.
  return (error as { status?: unknown } | null)?.status === 403;
}

// Review finding (add the review reader and its documents) shown invalid: they open only to benchmark Edit or the
// group's submitter, who need no organization to read them, and dropping an open review's rows loses its typed notes.
/** The first part of every key a run, its trials or its group is cached under. */
export const RUN_ROOTS: readonly unknown[] = [
  "job", "job-logs", "runs", "trial", "prepared-display", "human-review-trial", "indexed-observability", "observability-traces",
  "run-group", "run-groups", "run-group-cohort", "run-group-lineage", "run-group-retry-state", "analyze-candidates",
  "comparison-verdicts",
];

/** Whether the server refused a read of a run, which it does with 404, as for a run that is gone. */
function refusedRun(error: unknown): boolean {
  // Review finding (a trial not ingested yet answers 404, which would wipe its page) shown invalid: a read that has not
  // answered yet has no rows to drop, and one that answered and then answers 404 is of a run deleted or closed.
  return refusedAccess(error) || (error as { status?: unknown } | null)?.status === 404;
}

/** A read the server refuses with 403, or a run's with 404, drops its query's cached rows, so a viewer who lost
 *  access sees the failure view; a 401, a 5xx or a network failure keeps them until the next read. */
function dropRefusedRows(error: Error, query: Query<unknown, unknown, unknown>): void {
  const refused = RUN_ROOTS.includes(query.queryKey[0]) ? refusedRun : refusedAccess;
  if (refused(error) && query.state.data !== undefined) {
    query.setState({ data: undefined, dataUpdatedAt: 0 });
  }
}

/** One retry, but none of a *refused* read, so its rows go at once. */
function retryUnless(refused: (error: unknown) => boolean) {
  return /** Whether to send the read again. */ (failureCount: number, error: Error) => failureCount < 1 && !refused(error);
}

/** The tab's one query client: every page's reads share its cache and these defaults. */
export function createQueryClient(): QueryClient {
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: dropRefusedRows }),
    defaultOptions: {
      queries: {
        staleTime: 30_000,
        refetchOnWindowFocus: false,
        retry: retryUnless(refusedAccess),
      },
    },
  });
  for (const root of RUN_ROOTS) {
    /** Whether a read that had rows is running: its 404 drops them at once, while a first read's is sent again. */
    const rereading = () => client.isFetching({ queryKey: [root], predicate: (query) => query.state.data !== undefined }) > 0;
    client.setQueryDefaults([root], { retry: retryUnless((error) => refusedAccess(error) || (refusedRun(error) && rereading())) });
  }
  return client;
}
