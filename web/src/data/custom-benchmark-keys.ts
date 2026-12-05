import { behindForksKeys } from "./behind-forks-hooks";
import type { CommunityFilters } from "./custom-benchmarks-client";

/** React Query key builders for custom benchmarks, members, counts, rounds, and leaderboards. */
export const customBenchmarkKeys = {
  /** Root prefix for one signed-in user's custom benchmark queries. */
  all: (devUserId: string) => ["custom-benchmarks", devUserId] as const,
  /** Query key for custom benchmarks shared with *userId*. */
  shared: (userId: string) => ["custom-benchmarks", userId, "shared"] as const,
  /** Query key for community benchmarks filtered by *filters*. */
  community: (userId: string, filters: CommunityFilters = {}) =>
    [
      "custom-benchmarks",
      userId,
      "community",
      filters.q ?? "",
      filters.domain ?? "",
      filters.capability ?? "",
    ] as const,
  /** Query key for *devUserId*'s own custom benchmark list. */
  list: (devUserId: string) => ["custom-benchmarks", devUserId, "list"] as const,
  /** Query key for one custom benchmark header. */
  detail: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId] as const,
  /** Query key for one custom benchmark's REST member walk. */
  members: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "members"] as const,
  /** Prefix covering page counts and shared unrunnable ids for one custom benchmark. */
  memberCounts: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "member-counts"] as const,
  /** Shared cache key for benchmark-wide unrunnable member ids for one membership snapshot. */
  memberUnrunnable: (devUserId: string, benchmarkId: string, membershipKey = "") =>
    ["custom-benchmarks", devUserId, benchmarkId, "member-counts", "unrunnable", membershipKey] as const,
  /** Query key for one visible member page's batched viewer facts. */
  memberCountsForPage: (
    devUserId: string,
    benchmarkId: string,
    taskIds: readonly string[],
    membershipKey = "",
  ) =>
    ["custom-benchmarks", devUserId, benchmarkId, "member-counts", membershipKey, ...taskIds] as const,
  behindForks: behindForksKeys.list,
  behindForksSummary: behindForksKeys.summary,
  /** Query key for one custom benchmark's rounds list. */
  rounds: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "rounds"] as const,
  /** Query key for one custom benchmark's leaderboard prefix. */
  leaderboard: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "leaderboard"] as const,
};
