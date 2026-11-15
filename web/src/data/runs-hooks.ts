/**
 * TanStack Query over `runs-client.ts`.
 *
 * A file of its own rather than an append to `hooks.ts`, following
 * `dataset-pipeline-hooks.ts`: the runs surface is a page, not a module, so
 * nothing here belongs in the host's resource envelopes, and keeping it apart
 * means the streaming lane and this one do not edit the same file.
 */

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useState } from "react";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useZeroConnected, useZeroJobs } from "@/lib/zero-reads";

import { cancelRun, retryAgentRun } from "./client";
import {
  fetchActiveRuns,
  fetchTaskRunBatch,
  fetchRuns,
  isActiveRunStatus,
  runStatusSchema,
  type RunPage,
  type RunQuery,
  type RunTrialSummary,
} from "./runs-client";
import { createRunTrialSummaryLoader } from "./run-trial-summary-loader";
import { queryKeys } from "./hooks";
import { humanReviewKeys } from "./human-reviews-client";

const trialSummaryLoaders = new WeakMap<QueryClient, ReturnType<typeof createRunTrialSummaryLoader>>();

export const runKeys = {
  list: (devUserId: string, query: RunQuery) =>
    ["runs", "list", devUserId, query] as const,
  active: (devUserId: string, query: RunQuery) =>
    ["runs", "active", devUserId, query] as const,
  taskBatch: (devUserId: string, taskIds: readonly string[], limit: number) =>
    ["runs", "task-batch", devUserId, taskIds, limit] as const,
  trialSummary: (userId: string, trialId: string) => ["runs", "trial-summary", userId, trialId] as const,
  trialSummaries: (userId: string, trialIds: readonly string[]) => ["runs", "trial-summaries", userId, trialIds] as const,
};

/** Refetch every read that counts saved decisions: run lists, task trial lists, trial pages.
 *  Each call names its key prefix; a predicate-only invalidation purges the benchmark cache. */
export function invalidatePreferenceReads(client: QueryClient): Promise<void> {
  const runs = runKeys.list("", {})[0];
  // Trial summaries cache a run's evidence, which counts no decision.
  const summaries = new Set<unknown>([runKeys.trialSummary("", "")[1], runKeys.trialSummaries("", [])[1]]);
  const [taskRoot, , , taskRuns] = queryKeys.taskRuns("", "");
  return Promise.all([
    client.invalidateQueries({ queryKey: [runs], predicate: ({ queryKey }) => !summaries.has(queryKey[1]) }),
    client.invalidateQueries({ queryKey: humanReviewKeys.trial("", "").slice(0, 1) }),
    client.invalidateQueries({ queryKey: [taskRoot], predicate: ({ queryKey }) => queryKey[3] === taskRuns }),
  ]).then(() => undefined);
}

/** Cache completed details by viewer and share serial bounded reads across mounted tables. */
export function useRunTrialSummaries(userId: string, trialIds: readonly string[]) {
  const client = useQueryClient();
  let load = trialSummaryLoaders.get(client);
  if (!load) {
    load = createRunTrialSummaryLoader();
    trialSummaryLoaders.set(client, load);
  }
  const queryKey = runKeys.trialSummaries(userId, trialIds);
  /** Reuse resolved details, including explicit unavailable results, when groups change. */
  function cached() {
    const summaries: Record<string, RunTrialSummary | null> = {};
    for (const id of trialIds) {
      const value = client.getQueryData<RunTrialSummary | null>(runKeys.trialSummary(userId, id));
      if (value !== undefined) summaries[id] = value;
    }
    return summaries;
  }
  const query = useQuery({
    queryKey, enabled: trialIds.length > 0, initialData: cached, staleTime: 0, retry: false,
    queryFn: async ({ signal }) => {
      const summaries = cached();
      const missing = trialIds.filter((id) => !(id in summaries));
      for (let offset = 0; offset < missing.length; offset += 100) {
        signal.throwIfAborted();
        const chunk = missing.slice(offset, offset + 100);
        const response = await load(userId, chunk, signal);
        for (const id of chunk) {
          summaries[id] = response[id] ?? null;
          client.setQueryData(runKeys.trialSummary(userId, id), summaries[id]);
        }
        client.setQueryData(queryKey, { ...summaries });
      }
      return summaries;
    },
  });
  return { summaries: query.data, error: query.error, retry: query.refetch };
}

/** A run in flight moves; the surface that shows it waits on its job to change. */
// Review note: the set changes, and the stream reopens with one authorization read, only
// when a run enters or leaves the active list, which re-reads that list anyway. Run rows
// carry no submitter, so the viewer's own jobs cannot be dropped in favour of `user_runs:`.
function activeJobSubjects(page: RunPage | null | undefined, staged: (jobId: string) => boolean = () => false): (string | null)[] {
  // A run whose status the replica carries waits only on the columns its row reads from REST.
  return (page?.items ?? []).filter((run) => isActiveRunStatus(run.status))
    .map((run) => (staged(run.jobId) ? liveSubject.jobStage : liveSubject.job)(run.jobId));
}

/** A page with each listed active run's replica status laid over its REST row, and which runs the replica
 *  carries; a moved status drops the row's stage, which stays REST's, until the next read brings it. */
function useReplicatedStatus(page: RunPage | null | undefined): { data: RunPage | null | undefined; staged: (jobId: string) => boolean } {
  const connected = useZeroConnected();
  const rows = useZeroJobs((page?.items ?? []).map((run) => run.jobId), Boolean(page?.items.length));
  const delivered = Array.isArray(rows) ? rows : undefined;
  const covered = new Set(delivered?.map((row) => row.jobId));
  // Connected and still delivering counts as carried, so the stream does not reopen when rows land.
  const staged = (jobId: string) => connected && (rows === undefined || covered.has(jobId));
  if (!page || !delivered) return { data: page, staged };
  const live = new Map(delivered.flatMap((row) => {
    const status = runStatusSchema.safeParse(row.status);
    return status.success ? [[row.jobId, { status: status.data, startedAt: row.startedAt }] as const] : [];
  }));
  // A settled REST row stays settled: a replica behind the read cannot move it back.
  const items = page.items.map((run) => {
    const replica = live.get(run.jobId);
    if (!replica || replica.status === run.status || !isActiveRunStatus(run.status)) return run;
    // A start moves the start time with the status, and Zero carries both, so it costs no read.
    const started = run.startedAt == null && replica.startedAt != null ? { startedAt: new Date(replica.startedAt).toISOString() } : {};
    return { ...run, status: replica.status, ...started, stage: null };
  });
  return { data: { ...page, items }, staged };
}

/** The subject that says a list changed: a run moving adds a row to a list filtered to an active
 *  status and reorders one sorted by status, which `user_runs:` leaves out. */
function runListSubject(devUserId: string, query: RunQuery) {
  const moves = query.sort === "status" || [query.status ?? []].flat().some(isActiveRunStatus);
  return moves ? liveSubject.user(devUserId) : liveSubject.userRuns(devUserId);
}

/** One page of the viewer's runs, re-read when their runs change or a listed active run
 *  moves; `enabled: false` holds the read and its subscription. */
export function useRuns(
  devUserId: string,
  query: RunQuery = {},
  options: { enabled?: boolean } = {},
) {
  const queryKey = runKeys.list(devUserId, query);
  const runs = useQuery({
    queryKey,
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: async ({ signal }) =>
      (await fetchRuns(query, signal)) ?? null,
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: (previous) => previous,
    enabled: options.enabled,
  });
  const live = useReplicatedStatus(runs.data);
  // The viewer's runs appearing, finishing or going, plus each run REST still shows moving:
  // a replica showing it finished must not drop the subject whose notice brings the final read.
  useLiveSubjects([options.enabled !== false && runListSubject(devUserId, query), ...activeJobSubjects(runs.data, live.staged)], queryKey);
  // Same result object with the replica's statuses laid over its rows; the data's type is unchanged.
  return { ...runs, data: live.data } as typeof runs;
}

/** Fetch expanded tasks together while their view is active; `live` re-reads them as the
 *  viewer's runs finish or go and, while scores are being stored, when that drain lands. */
export function useTaskRunBatch(
  devUserId: string,
  taskIds: readonly string[],
  limit: number,
  options: { live?: boolean; enabled?: boolean } = {},
) {
  const queryKey = runKeys.taskBatch(devUserId, taskIds, limit);
  const enabled = taskIds.length > 0 && (options.enabled ?? true);
  const batch = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (await fetchTaskRunBatch(taskIds, limit, signal)) ?? null,
    enabled,
  });
  const updating = [...(batch.data?.values() ?? [])].some((page) => page.scoresUpdating);
  useLiveSubjects([enabled && options.live && liveSubject.userRuns(devUserId),
    enabled && options.live && updating && liveSubject.scores], queryKey);
  return batch;
}

/** The viewer's queued and running runs, re-read as runs start or end and on each listed run still moving. */
export function useActiveRuns(devUserId: string, query: RunQuery = {}) {
  const queryKey = runKeys.active(devUserId, query);
  // An empty active list is exactly the state a new run interrupts: it waits on the
  // viewer's runs, and on each listed run still moving.
  const active = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (await fetchActiveRuns(query, signal)) ?? null,
    placeholderData: (previous) => previous,
  });
  const live = useReplicatedStatus(active.data);
  useLiveSubjects([runListSubject(devUserId, query), ...activeJobSubjects(active.data, live.staged)], queryKey);
  // Same result object with the replica's statuses laid over its rows; the data's type is unchanged.
  return { ...active, data: live.data } as typeof active;
}

export function useCancelRun() {
  const queryClient = useQueryClient();
  const [pendingIds, setPendingIds] = useState<ReadonlySet<string>>(new Set());
  const [errors, setErrors] = useState<ReadonlyMap<string, string>>(new Map());

  const cancel = useCallback(
    async (jobId: string) => {
      setPendingIds((current) => new Set(current).add(jobId));
      setErrors((current) => {
        const next = new Map(current);
        next.delete(jobId);
        return next;
      });

      try {
        await cancelRun(jobId);
        await queryClient.invalidateQueries({ queryKey: ["runs"] });
      } catch (error) {
        setErrors((current) =>
          new Map(current).set(
            jobId,
            error instanceof Error ? error.message : "Cancellation failed",
          ),
        );
      } finally {
        setPendingIds((current) => {
          const next = new Set(current);
          next.delete(jobId);
          return next;
        });
      }
    },
    [queryClient],
  );

  return { cancel, pendingIds, errors } as const;
}

export function useRetryAgentRun() {
  const queryClient = useQueryClient();
  const [pendingIds, setPendingIds] = useState<ReadonlySet<string>>(new Set());
  const [errors, setErrors] = useState<ReadonlyMap<string, string>>(new Map());

  const retry = useCallback(
    async (jobId: string) => {
      setPendingIds((current) => new Set(current).add(jobId));
      setErrors((current) => {
        const next = new Map(current);
        next.delete(jobId);
        return next;
      });
      try {
        await retryAgentRun(jobId);
        await queryClient.invalidateQueries({ queryKey: ["runs"] });
      } catch (error) {
        setErrors((current) =>
          new Map(current).set(
            jobId,
            error instanceof Error ? error.message : "Agent retry failed",
          ),
        );
      } finally {
        setPendingIds((current) => {
          const next = new Set(current);
          next.delete(jobId);
          return next;
        });
      }
    },
    [queryClient],
  );

  return { retry, pendingIds, errors } as const;
}
