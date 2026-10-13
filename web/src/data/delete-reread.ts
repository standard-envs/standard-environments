import type { QueryClient } from "@tanstack/react-query";

import type { PlatformJob } from "@/data/client";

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

/** Drops the owner's cached job, log, trial and active-run reads of deleted runs, so no
    view shows a purged transcript; *trialIds* adds trials the caller already knows. */
export async function forgetDeletedRuns(
  client: QueryClient,
  userId: string,
  jobIds: readonly string[],
  trialIds: readonly string[] = [],
) {
  const deletedJobs = new Set(jobIds);
  const deletedTrials = new Set(trialIds);
  for (const [key, job] of client.getQueriesData<PlatformJob>({ queryKey: ["job"] })) {
    if (key[2] === userId && job && deletedJobs.has(job.id)) {
      for (const trial of [...job.trialIds, ...job.liveTrialIds]) deletedTrials.add(trial);
    }
  }
  for (const [key, state] of client.getQueriesData<{
    active?: PlatformJob;
    latestSeen?: PlatformJob;
    trackedJobId?: string;
  }>({ queryKey: ["active-run"] })) {
    if (key[2] !== userId || !state) continue;
    for (const job of [state.active, state.latestSeen]) {
      if (job && deletedJobs.has(job.id)) {
        for (const trial of [...job.trialIds, ...job.liveTrialIds]) deletedTrials.add(trial);
      }
    }
    if (
      deletedJobs.has(state.trackedJobId ?? "") ||
      (state.active && deletedJobs.has(state.active.id))
    ) {
      client.removeQueries({ queryKey: key, exact: true });
    }
  }
  /** Match only the owner's deleted job and retained-trial cache entries. */
  const removedQuery = ({ queryKey: key }: { queryKey: readonly unknown[] }) =>
    (key[0] === "job" && key[2] === userId && deletedJobs.has(String(key[1]))) ||
    (key[0] === "job-logs" && key[1] === userId && deletedJobs.has(String(key[2]))) ||
    (key[0] === "trial" && deletedTrials.has(String(key[1])) &&
      (key[2] === userId || key.at(-1) === userId));
  await client.cancelQueries({ predicate: removedQuery });
  client.removeQueries({ predicate: removedQuery });
}
