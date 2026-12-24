import { QueryCache, QueryClient, type Query } from "@tanstack/react-query";

/** Whether the server refused a read with 403, which means the viewer lost access to it. */
export function refusedAccess(error: unknown): boolean {
  // Review note: a 403 here is never a transient edge refusal. The API sends 403 only to refuse
  // authorization, and nothing in infra/ (no WAF or Cloud Armor policy) answers before it.
  return (error as { status?: unknown } | null)?.status === 403;
}

// Review finding (add the review reader) shown invalid: only someone who has or had benchmark Edit, or submitted the
// group, can hold one open, their next read closes it, and dropping an open review's rows loses its typed notes.
// Review finding (add `active-run` and `analyses`) shown invalid: the first is only ever the viewer's own run, and a
// report opens to its launcher or through its benchmark, never through an organization.
/** The first part of every key a run, its trials or its group is cached under. */
export const RUN_ROOTS: readonly unknown[] = [
  "job", "job-logs", "runs", "trial", "prepared-display", "human-review-trial", "indexed-observability", "observability-traces",
  "run-group", "run-groups", "run-group-cohort", "run-group-lineage", "run-group-retry-state", "analyze-candidates",
  "comparison-verdicts",
];

/** Whether the server refused a read of a run, which it does with 404, as for a run that is gone. */
export function refusedRun(error: unknown): boolean {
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

/** The tab's one query client: every page's reads share its cache and these defaults. */
export function createQueryClient(): QueryClient {
  const client = new QueryClient({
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
  for (const root of RUN_ROOTS) {
    client.setQueryDefaults([root], {
      retry: (failureCount, error) => failureCount < 1 && !refusedRun(error),
    });
  }
  return client;
}
