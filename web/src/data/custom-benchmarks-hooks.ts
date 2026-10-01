import { useQuery } from "@tanstack/react-query";

import {
  fetchCustomBenchmark,
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarks,
  fetchTaxonomyRegistry,
  type CustomBenchmarkMember,
} from "./custom-benchmarks-client";

export const customBenchmarkKeys = {
  all: (devUserId: string) => ["custom-benchmarks", devUserId] as const,
  list: (devUserId: string) => ["custom-benchmarks", devUserId, "list"] as const,
  detail: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId] as const,
  members: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "members"] as const,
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
  return useQuery({
    queryKey: customBenchmarkKeys.list(devUserId),
    queryFn: ({ signal }) => fetchCustomBenchmarks(signal),
    enabled,
  });
}

/** One of the caller's custom benchmarks. */
export function useCustomBenchmark(devUserId: string, benchmarkId: string) {
  return useQuery({
    queryKey: customBenchmarkKeys.detail(devUserId, benchmarkId),
    queryFn: ({ signal }) => fetchCustomBenchmark(benchmarkId, signal),
  });
}

/** Every member, paged through: saving an order posts the full list. */
export function useCustomBenchmarkMembers(
  devUserId: string,
  benchmarkId: string,
  enabled = true,
  refetchInterval: number | false = false,
) {
  return useQuery({
    queryKey: customBenchmarkKeys.members(devUserId, benchmarkId),
    enabled,
    refetchInterval,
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
