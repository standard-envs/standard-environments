/**
 * TanStack Query over `runs-client.ts`.
 *
 * A file of its own rather than an append to `hooks.ts`, following
 * `dataset-pipeline-hooks.ts`: the runs surface is a page, not a module, so
 * nothing here belongs in the host's resource envelopes, and keeping it apart
 * means the streaming lane and this one do not edit the same file.
 */

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useState } from "react";

import { cancelRun, retryAgentRun } from "./client";
import {
  fetchActiveRuns,
  fetchRuns,
  isActiveRunStatus,
  type RunPage,
  type RunQuery,
} from "./runs-client";

export const runKeys = {
  list: (devUserId: string, query: RunQuery) =>
    ["runs", "list", devUserId, query] as const,
  active: (devUserId: string, query: RunQuery) =>
    ["runs", "active", devUserId, query] as const,
};

/** A run in flight moves; the surface that shows it has to move with it. */
const ACTIVE_POLL_INTERVAL_MS = 5_000;

function hasActiveRow(page: RunPage | null | undefined): boolean {
  return page?.items.some((run) => isActiveRunStatus(run.status)) ?? false;
}

export function useRuns(
  devUserId: string,
  query: RunQuery = {},
  options: { refetchInterval?: number | false } = {},
) {
  return useQuery({
    queryKey: runKeys.list(devUserId, query),
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: async ({ signal }) =>
      (await fetchRuns(devUserId, query, signal)) ?? null,
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: (previous) => previous,
    refetchInterval: options.refetchInterval ?? ((query_) =>
      hasActiveRow(query_.state.data) ? ACTIVE_POLL_INTERVAL_MS : false),
  });
}

export function useActiveRuns(devUserId: string, query: RunQuery = {}) {
  return useQuery({
    queryKey: runKeys.active(devUserId, query),
    queryFn: async ({ signal }) =>
      (await fetchActiveRuns(devUserId, query, signal)) ?? null,
    placeholderData: (previous) => previous,
    // Unconditional: an empty active list is exactly the state a new run has
    // to interrupt, so it is the one case that must keep asking.
    refetchInterval: ACTIVE_POLL_INTERVAL_MS,
  });
}

export function useCancelRun(devUserId: string) {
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
        await cancelRun(jobId, devUserId);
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
    [devUserId, queryClient],
  );

  return { cancel, pendingIds, errors } as const;
}

export function useRetryAgentRun(devUserId: string) {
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
        await retryAgentRun(jobId, devUserId);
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
    [devUserId, queryClient],
  );

  return { retry, pendingIds, errors } as const;
}
