import type { QueryClient } from "@tanstack/react-query";

/** Every read a task, benchmark or draft delete can change, as query-key prefixes. */
const DELETE_AFFECTED = [
  "custom-benchmarks",
  "tasks",
  "runs",
  "run-groups",
  "run-group",
  "run-group-cohort",
  "run-group-lineage",
  "run-group-retry-state",
  "repo-sources",
  "drafts",
] as const;

/** Rereads every list a delete changes, so no delete path leaves another one stale. */
export function rereadAfterDelete(queryClient: QueryClient) {
  return Promise.all(
    DELETE_AFFECTED.map((key) => queryClient.invalidateQueries({ queryKey: [key] })),
  );
}
