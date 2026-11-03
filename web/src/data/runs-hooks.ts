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

import { cancelRun, retryAgentRun } from "./client";
import {
  fetchActiveRuns,
  fetchTaskRunBatch,
  fetchRuns,
  isActiveRunStatus,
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

/** A run in flight moves; the surface that shows it has to move with it. */
const ACTIVE_POLL_INTERVAL_MS = 5_000;

function hasActiveRow(page: RunPage | null | undefined): boolean {
  return page?.items.some((run) => isActiveRunStatus(run.status)) ?? false;
}

export function useRuns(
  devUserId: string,
  query: RunQuery = {},
  options: { enabled?: boolean; refetchInterval?: number | false } = {},
) {
  return useQuery({
    queryKey: runKeys.list(devUserId, query),
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: async ({ signal }) =>
      (await fetchRuns(query, signal)) ?? null,
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: (previous) => previous,
    enabled: options.enabled,
    refetchInterval: options.refetchInterval ?? ((query_) =>
      hasActiveRow(query_.state.data) ? ACTIVE_POLL_INTERVAL_MS : false),
  });
}

/** Fetch expanded tasks together while their view is active. */
export function useTaskRunBatch(
  devUserId: string,
  taskIds: readonly string[],
  limit: number,
  options: { refetchInterval?: number | false; enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: runKeys.taskBatch(devUserId, taskIds, limit),
    queryFn: async ({ signal }) =>
      (await fetchTaskRunBatch(taskIds, limit, signal)) ?? null,
    enabled: taskIds.length > 0 && (options.enabled ?? true),
    refetchInterval: options.refetchInterval,
  });
}

export function useActiveRuns(devUserId: string, query: RunQuery = {}) {
  return useQuery({
    queryKey: runKeys.active(devUserId, query),
    queryFn: async ({ signal }) =>
      (await fetchActiveRuns(query, signal)) ?? null,
    placeholderData: (previous) => previous,
    // Unconditional: an empty active list is exactly the state a new run has
    // to interrupt, so it is the one case that must keep asking.
    refetchInterval: ACTIVE_POLL_INTERVAL_MS,
  });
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
