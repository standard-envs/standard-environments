import { useBenchmarkQuery } from "@/lib/benchmark-cache/provider";
import { type QueryFilters, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  fetchCustomBenchmark,
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarks,
  fetchSharedCustomBenchmarks,
  fetchTaxonomyRegistry,
  type CustomBenchmarkMember,
} from "./custom-benchmarks-client";
import { fetchCustomBenchmarkRounds } from "./custom-benchmark-rounds-client";
import { fetchRunGroup, type BenchmarkSource } from "./run-groups-client";
import { useRunGroups } from "./run-groups-hooks";

/** How often a group pushed off the watched page is reread until it settles. */
const FOLLOWED_GROUP_POLL_MS = 5_000;

export const customBenchmarkKeys = {
  all: (devUserId: string) => ["custom-benchmarks", devUserId] as const,
  shared: (userId: string) => ["custom-benchmarks", userId, "shared"] as const,
  list: (devUserId: string) => ["custom-benchmarks", devUserId, "list"] as const,
  detail: (devUserId: string, benchmarkId: string, readEpoch = 0) =>
    ["custom-benchmarks", devUserId, benchmarkId, ...(readEpoch > 0 ? ["sync-fallback", readEpoch] : [])] as const,
  members: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "members"] as const,
  rounds: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "rounds"] as const,
  leaderboard: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "leaderboard"] as const,
  taxonomy: () => ["custom-benchmarks", "taxonomy"] as const,
};

/** The taxonomy registry; it changes only on deploy, so it goes stale after 10 minutes. */
export function useTaxonomyRegistry() {
  return useQuery({
    queryKey: customBenchmarkKeys.taxonomy(),
    queryFn: ({ signal }) => fetchTaxonomyRegistry(signal),
    staleTime: 10 * 60_000,
  });
}

/** The caller's custom benchmarks, keyed by user so a sign-in switch refetches. */
export function useCustomBenchmarks(devUserId: string, enabled = true) {
  return useBenchmarkQuery({
    queryKey: customBenchmarkKeys.list(devUserId),
    queryFn: ({ signal }) => fetchCustomBenchmarks(signal),
    enabled,
  });
}

/** One of the caller's custom benchmarks. */
export function useCustomBenchmark(devUserId: string, benchmarkId: string, readEpoch = 0) {
  return useBenchmarkQuery({
    queryKey: customBenchmarkKeys.detail(devUserId, benchmarkId, readEpoch),
    enabled: Number.isFinite(readEpoch),
    queryFn: ({ signal }) => fetchCustomBenchmark(benchmarkId, signal),
  });
}

/** Every member, paged through: saving an order posts the full list. */
export function useCustomBenchmarkMembers(
  devUserId: string,
  benchmarkId: string,
  enabled = true,
) {
  return useQuery({
    queryKey: customBenchmarkKeys.members(devUserId, benchmarkId),
    enabled,
    queryFn: async ({ signal }) => {
      const members: CustomBenchmarkMember[] = [];
      for (;;) {
        const page = await fetchCustomBenchmarkMembers(
          benchmarkId,
          { offset: members.length },
          signal,
        );
        members.push(...page.items);
        if (page.items.length === 0 || members.length >= page.total) return members;
      }
    },
  });
}

/** Whether a run group still has tasks queued or running. */
function groupActive(group: { readonly progress: { readonly queuedCount: number; readonly runningCount: number } }) {
  return group.progress.queuedCount > 0 || group.progress.runningCount > 0;
}

/** Refresh members and scores for newly observed settled groups, including the first read.
 * Follow active groups that leave the page; return whether any are still working. */
export function useMembersRefreshOnSettle(devUserId: string, source: BenchmarkSource, benchmarkId: string) {
  const queryClient = useQueryClient();
  const groups = useRunGroups(devUserId, source, { limit: 50, offset: 0 });
  const seen = useRef<{ readonly active: ReadonlySet<string>; readonly inactive: ReadonlySet<string> } | null>(null);
  const [offPage, setOffPage] = useState<readonly string[]>([]);
  const followed = useQueries({
    queries: offPage.map((groupId) => ({
      queryKey: ["run-group", devUserId, groupId],
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroup(groupId, signal),
      // A followed group stops polling once it settles.
      refetchInterval: (query: { state: { data?: { progress: { queuedCount: number; runningCount: number } } } }) =>
        query.state.data && !groupActive(query.state.data) ? false : FOLLOWED_GROUP_POLL_MS,
    })),
  });
  const refresh = useCallback(() => {
    const filters: QueryFilters[] = [
      { queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) },
      { queryKey: customBenchmarkKeys.members(devUserId, benchmarkId), exact: true },
      { queryKey: customBenchmarkKeys.rounds(devUserId, benchmarkId), exact: true },
    ];
    for (const filter of filters) {
      // Cancel an initial read too: it may have started before grades were committed.
      void queryClient.cancelQueries(filter).then(() => queryClient.invalidateQueries(filter));
    }
  }, [benchmarkId, devUserId, queryClient]);

  useEffect(() => {
    const items = groups.data?.items;
    if (!items) return;
    const active = new Set(items.filter(groupActive).map((group) => group.groupId));
    const inactive = new Set(items.filter((group) => !groupActive(group)).map((group) => group.groupId));
    const previous = seen.current;
    seen.current = { active, inactive: new Set([...(previous?.inactive ?? []), ...inactive]) };
    if ([...inactive].some((id) => !previous?.inactive.has(id))) refresh();
    if (!previous) return;
    const left = [...previous.active].filter((id) => !active.has(id) && !inactive.has(id));
    if (left.length > 0) setOffPage((current) => [...new Set([...current, ...left])]);
  }, [groups.data, refresh]);

  const settledKey = offPage
    .filter((_, index) => {
      const group = followed[index]?.data;
      return group !== undefined && !groupActive(group);
    })
    .join();
  const handled = useRef(new Set<string>());
  useEffect(() => {
    const fresh = settledKey.split(",").filter((id) => id && !handled.current.has(id));
    if (fresh.length === 0) return;
    for (const id of fresh) handled.current.add(id);
    refresh();
  }, [settledKey, refresh]);
  return (
    (groups.data?.items.some(groupActive) ?? false) ||
    followed.some((query) => query.data === undefined || groupActive(query.data))
  );
}

/** How often rounds are reread while one is still in progress. */
const ROUNDS_POLL_MS = 10_000;

/** The benchmark's rounds; rereads every few seconds while a run group works, a round
 * is in progress or its scores are still being stored, so new scores show unreloaded. */
export function useCustomBenchmarkRounds(devUserId: string, benchmarkId: string, working = false) {
  return useQuery({
    queryKey: customBenchmarkKeys.rounds(devUserId, benchmarkId),
    queryFn: ({ signal }) => fetchCustomBenchmarkRounds(benchmarkId, signal),
    refetchInterval: (query) =>
      working || query.state.data?.scoresUpdating
        || query.state.data?.items.some((round) => !round.complete) ? ROUNDS_POLL_MS : false,
  });
}


/** Benchmarks explicitly shared with the signed-in account. */
export function useSharedBenchmarks(userId: string) {
  return useQuery({
    queryKey: customBenchmarkKeys.shared(userId),
    queryFn: ({ signal }) => fetchSharedCustomBenchmarks(signal),
  });
}
