import { useBenchmarkQuery } from "@/lib/benchmark-cache/provider";
import { type QueryFilters, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import {
  fetchBehindForksSummary,
  fetchCommunityBenchmarks,
  fetchCustomBenchmark,
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarks,
  fetchSharedCustomBenchmarks,
  fetchTaxonomyRegistry,
  type CommunityFilters,
  type CustomBenchmarkMember,
} from "./custom-benchmarks-client";
import { fetchCustomBenchmarkRounds } from "./custom-benchmark-rounds-client";
import { fetchRunGroup, type BenchmarkSource } from "./run-groups-client";
import { groupActive, useRunGroups } from "./run-groups-hooks";

export const customBenchmarkKeys = {
  all: (devUserId: string) => ["custom-benchmarks", devUserId] as const,
  shared: (userId: string) => ["custom-benchmarks", userId, "shared"] as const,
  community: (userId: string, filters: CommunityFilters = {}) =>
    ["custom-benchmarks", userId, "community", filters.q ?? "", filters.domain ?? "", filters.capability ?? ""] as const,
  list: (devUserId: string) => ["custom-benchmarks", devUserId, "list"] as const,
  detail: (devUserId: string, benchmarkId: string) => ["custom-benchmarks", devUserId, benchmarkId] as const,
  members: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "members"] as const,
  behindForks: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "behind-forks"] as const,
  behindForksSummary: (devUserId: string, benchmarkId: string) =>
    [...customBenchmarkKeys.behindForks(devUserId, benchmarkId), "summary"] as const,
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

/** One of the caller's custom benchmarks, read again under the same key each time `readEpoch` moves forward,
 *  so the page keeps its data until that read answers. An infinite epoch starts no re-read, even on focus or reconnect. */
export function useCustomBenchmark(devUserId: string, benchmarkId: string, readEpoch = 0) {
  const queryClient = useQueryClient();
  const away = !Number.isFinite(readEpoch);
  const query = useBenchmarkQuery({
    queryKey: customBenchmarkKeys.detail(devUserId, benchmarkId),
    queryFn: ({ signal }) => fetchCustomBenchmark(benchmarkId, signal),
    ...(away ? { refetchOnWindowFocus: false, refetchOnReconnect: false } : {}),
  });
  // The last finite epoch seen, so a mount on an infinite one still re-reads at the first finite boundary.
  const readAt = useRef(Number.isFinite(readEpoch) ? readEpoch : 0);
  const { refetch } = query;
  useEffect(() => {
    if (!Number.isFinite(readEpoch)) return;
    // A read in flight began before this boundary, and refetch() joins it while no data is loaded, so cancel it first.
    if (readEpoch > readAt.current) {
      void queryClient.cancelQueries({ queryKey: customBenchmarkKeys.detail(devUserId, benchmarkId), exact: true }).then(() => refetch());
    }
    readAt.current = readEpoch;
  }, [queryClient, devUserId, benchmarkId, readEpoch, refetch]);
  return query;
}

/** Checks only whether the owner's header should offer Update all. */
export function useBehindForksSummary(devUserId: string, benchmarkId: string, enabled: boolean) {
  return useQuery({
    queryKey: customBenchmarkKeys.behindForksSummary(devUserId, benchmarkId),
    enabled,
    retry: false,
    queryFn: ({ signal }) => fetchBehindForksSummary(benchmarkId, signal),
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

/** Refresh members and scores for groups seen settling after the first read, and follow
 * active groups that leave the page until they settle. */
export function useMembersRefreshOnSettle(devUserId: string, source: BenchmarkSource, benchmarkId: string) {
  const queryClient = useQueryClient();
  const groups = useRunGroups(devUserId, source, { limit: 50, offset: 0 });
  const seen = useRef<{ readonly active: ReadonlySet<string>; readonly inactive: ReadonlySet<string> } | null>(null);
  const [offPage, setOffPage] = useState<readonly string[]>([]);
  const followed = useQueries({
    queries: offPage.map((groupId) => ({
      queryKey: ["run-group", devUserId, groupId],
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroup(groupId, signal),
    })),
  });
  // A followed group re-reads on its own changes until it visibly settles.
  // Review finding (run_group stream wake) shown invalid: events carry only the
  // group subject, and server-authorized refetches return the same withheld row.
  useLiveSubjects(offPage.filter((_, index) => {
    const group = followed[index]?.data;
    return group === undefined || !group.trialDataVisible || groupActive(group);
  }).map((groupId) => liveSubject.runGroup(groupId)), ["run-group", devUserId]);
  const refresh = useCallback(() => {
    const filters: QueryFilters[] = [
      { queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) },
      { queryKey: customBenchmarkKeys.members(devUserId, benchmarkId), exact: true },
      { queryKey: customBenchmarkKeys.rounds(devUserId, benchmarkId), exact: true },
    ];
    for (const filter of filters) {
      // Cancel a running read too: it may have started before grades were committed.
      void queryClient.cancelQueries(filter).then(() => queryClient.invalidateQueries(filter));
    }
  }, [benchmarkId, devUserId, queryClient]);

  useEffect(() => {
    const items = groups.data?.items;
    if (!items) return;
    const active = new Set(items.filter(
      /** Keep withheld rows followed until their settled result becomes visible. */
      (group) => !group.trialDataVisible || groupActive(group),
    ).map(/** Keep the listed group ID across refreshes. */ (group) => group.groupId));
    const inactive = new Set(items.filter(
      /** A withheld result cannot tell whether the group settled. */
      (group) => group.trialDataVisible && !groupActive(group),
    ).map(/** Keep the listed group ID across refreshes. */ (group) => group.groupId));
    const previous = seen.current;
    seen.current = { active, inactive: new Set([...(previous?.inactive ?? []), ...inactive]) };
    // Review finding (settled withheld flip / previous.inactive) shown invalid: 0 real
    // groups transition withheld -> visible for a viewer; 3 private-skill groups stay withheld.
    // Review note: the first answer is what this page opened on, so its groups restart nothing;
    // doing so restarted three reads on every open. A group settling between those reads and this
    // answer can leave Tasks run counts behind until the next settle or reload: the leaderboard
    // follows its stored row and rounds hear `user_runs:`. Closing it needs a finish time on groups.
    if (!previous) return;
    if ([...inactive].some((id) => !previous.inactive.has(id))) refresh();
    const listed = new Set(items.map((group) => group.groupId));
    const left = [...previous.active].filter((id) => !listed.has(id));
    if (left.length > 0) setOffPage((current) => [...new Set([...current, ...left])]);
  }, [groups.data, refresh]);

  const settledKey = offPage
    .filter((_, index) => {
      const group = followed[index]?.data;
      return group?.trialDataVisible === true && !groupActive(group);
    })
    .join();
  const handled = useRef(new Set<string>());
  useEffect(() => {
    const fresh = settledKey.split(",").filter((id) => id && !handled.current.has(id));
    if (fresh.length === 0) return;
    for (const id of fresh) handled.current.add(id);
    refresh();
  }, [settledKey, refresh]);
}

/** The benchmark's rounds; they re-read as the viewer's runs change and when stored
 *  scores commit, and `useMembersRefreshOnSettle` re-reads them as each listed group settles. */
export function useCustomBenchmarkRounds(devUserId: string, benchmarkId: string) {
  const queryKey = customBenchmarkKeys.rounds(devUserId, benchmarkId);
  const rounds = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchCustomBenchmarkRounds(benchmarkId, signal),
  });
  // The open scores subject stays on while scores are settled: a rounds store
  // that marks no board never sets scoresUpdating, and that commit is the event.
  useLiveSubjects([liveSubject.userRuns(devUserId), liveSubject.scores], queryKey);
  return rounds;
}


/** Benchmarks explicitly shared with the signed-in account. */
export function useSharedBenchmarks(userId: string) {
  return useQuery({
    queryKey: customBenchmarkKeys.shared(userId),
    queryFn: ({ signal }) => fetchSharedCustomBenchmarks(signal),
  });
}

/** Published Community benchmarks matching the filters; they re-read when an admin
 *  publishes, changes or unpublishes one. */
export function useCommunityBenchmarks(userId: string, filters: CommunityFilters = {}) {
  const queryKey = customBenchmarkKeys.community(userId, filters);
  useLiveSubjects([liveSubject.community], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchCommunityBenchmarks(filters, signal),
  });
}
