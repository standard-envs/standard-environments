"use client";

import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { accessFailure } from "@/lib/benchmark-query";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroCustomMemberList, useZeroReadRevokedAt, type ZeroCustomMember } from "@/lib/zero-reads";
import { isQueryAccessRefused, isQueryScopeAccessRefused, useObserveQueryRefusals, useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import { customBenchmarkKeys } from "./custom-benchmark-keys";
import {
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarkTaskCounts,
  type CustomBenchmarkMember,
  type CustomBenchmarkTaskCounts,
} from "./custom-benchmarks-client";

/** Stale threshold matching QueryClient default so stale refetches revalidate unrunnable ids. */
const UNRUNNABLE_STALE_MS = 30_000;

let nextUnrunnableOrder = 0;
type UnrunnableOrderEntry = { latest: number; inFlight: number };
const latestUnrunnableOrder = new WeakMap<object, Map<string, UnrunnableOrderEntry>>();

/** Track the newest write order per `(QueryClient, unrunnableKey)` so overlapping scans never clobber newer data. */
function claimUnrunnableOrder(client: object, keyHash: string): number {
  let byKey = latestUnrunnableOrder.get(client);
  if (!byKey) {
    byKey = new Map();
    latestUnrunnableOrder.set(client, byKey);
  }
  const order = ++nextUnrunnableOrder;
  const existing = byKey.get(keyHash);
  byKey.set(keyHash, { latest: order, inFlight: (existing?.inFlight ?? 0) + 1 });
  return order;
}

/** Return true when *order* is still the latest started counts write for `(client, keyHash)`. */
function isLatestUnrunnableOrder(client: object, keyHash: string, order: number): boolean {
  return latestUnrunnableOrder.get(client)?.get(keyHash)?.latest === order;
}

/** Release one in-flight counts request and prune the key once no overlapping requests remain. */
function releaseUnrunnableOrder(client: object, keyHash: string): void {
  const byKey = latestUnrunnableOrder.get(client);
  const entry = byKey?.get(keyHash);
  if (!byKey || !entry) return;
  entry.inFlight -= 1;
  if (entry.inFlight <= 0) byKey.delete(keyHash);
}

/** Map one replicated custom member row into the `CustomBenchmarkMember` UI shape. */
function customMemberFromZero(row: ZeroCustomMember): CustomBenchmarkMember {
  return {
    ordinal: row.ordinal,
    runCount: 0,
    gradedTrialCount: undefined,
    canRun: false,
    task: {
      id: row.taskId,
      org: row.org,
      name: row.name,
      title: row.title,
      domain: row.domain ?? null,
      category: row.category ?? null,
      difficulty: row.difficulty ?? null,
      state: row.state as CustomBenchmarkMember["task"]["state"],
      version: row.version,
      digest: row.digest,
      tags: row.tags,
      appSlugs: row.appSlugs,
      createdAt: new Date(row.createdAt).toISOString(),
      provenance: row.provenance as CustomBenchmarkMember["task"]["provenance"],
      primaryDomainKey: row.primaryDomainKey ?? null,
      primaryCapabilityKey: row.primaryCapabilityKey ?? null,
      visibility: row.visibility as CustomBenchmarkMember["task"]["visibility"],
      contributorId: row.contributorId,
      isFork: row.forkedFromDigest !== null && row.forkedFromDigest !== undefined,
      sourceBenchmark: null,
      forkOrigin: null,
    },
  };
}

/** Every member in saved order from Zero when live, falling back to REST page walks. */
export function useCustomBenchmarkMembers(
  devUserId: string,
  benchmarkId: string,
  enabled = true,
  forceRest = false,
) {
  const zero = useZeroCustomMemberList(benchmarkId, enabled && !forceRest);
  const zeroRevoked = isZeroRevoked(zero);
  const providerRevokedAt = useZeroReadRevokedAt();
  const revokedAt = zeroRevoked ? zero.zeroReadRevokedAt : undefined;
  const zeroList =
    !forceRest && zero !== undefined && zero !== ZERO_PENDING && !zeroRevoked
      ? zero
      : undefined;
  const zeroPending = !forceRest && zero === ZERO_PENDING;
  const zeroMembers = useMemo(
    /** Map replicated Zero member rows into `CustomBenchmarkMember` objects. */
    () => (zeroList === undefined ? undefined : zeroList.items.map(customMemberFromZero)),
    [zeroList],
  );
  const zeroKey =
    zeroList === undefined
      ? undefined
      : `${devUserId}|${benchmarkId}|${zeroList.total}|${zeroList.items.map(/** Fingerprint one member row for stable retention. */ (r) => `${r.ordinal}:${r.taskId}:${r.digest}:${r.title}:${r.state}`).join(",")}`;
  // Retain settled Zero rows across tab hides and non-access REST fallback until fresh REST settles.
  const [retainedZero, setRetainedZero] = useState<{
    key: string;
    devUserId: string;
    benchmarkId: string;
    members: CustomBenchmarkMember[];
    restDataUpdateCount: number;
    restErrorUpdateCount: number;
  } | null>(null);
  const sameRetainedEntry =
    retainedZero?.devUserId === devUserId && retainedZero.benchmarkId === benchmarkId
      ? retainedZero
      : undefined;
  const queryClient = useQueryClient();
  const membersKey = customBenchmarkKeys.members(devUserId, benchmarkId);
  const restEnabled = enabled && (forceRest || zero === undefined || zeroRevoked);
  const revocationResetting = useZeroRevocationReset(membersKey, revokedAt);
  const revocationActive = zeroRevoked || providerRevokedAt !== undefined || revocationResetting;
  const rest = useQuery({
    queryKey: membersKey,
    enabled: restEnabled && !revocationResetting,
    // Force a fresh REST read when falling back from Zero or after revocation.
    staleTime: sameRetainedEntry !== undefined || revocationActive ? 0 : undefined,
    queryFn: /** Walk REST member pages in order when Zero cannot answer. */ async ({ signal }) => {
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
  const revocationGate = useZeroRevocationGate({
    queryKey: membersKey,
    revokedAt,
    resetting: revocationResetting,
    enabled: restEnabled,
    rest,
  });
  const restDataUpdateCount = queryClient.getQueryState(membersKey)?.dataUpdateCount ?? 0;
  const restFallbackActive = forceRest || (enabled && zero === undefined);
  const restFreshSinceZero =
    sameRetainedEntry === undefined
      ? rest.data !== undefined
      : rest.data !== undefined && restDataUpdateCount > sameRetainedEntry.restDataUpdateCount;
  const restErroredSinceZero =
    sameRetainedEntry === undefined
      ? rest.error !== null
      : rest.error !== null && rest.errorUpdateCount > sameRetainedEntry.restErrorUpdateCount;
  const restAccessRefusedSinceZero = restErroredSinceZero && accessFailure(rest.error);
  if (zeroMembers !== undefined && zeroKey !== undefined) {
    if (
      retainedZero?.key !== zeroKey ||
      retainedZero.restDataUpdateCount !== restDataUpdateCount ||
      retainedZero.restErrorUpdateCount !== rest.errorUpdateCount
    ) {
      setRetainedZero({
        key: zeroKey,
        devUserId,
        benchmarkId,
        members: zeroMembers,
        restDataUpdateCount,
        restErrorUpdateCount: rest.errorUpdateCount,
      });
    }
  } else if (
    retainedZero !== null &&
    (revocationActive ||
      (restFallbackActive && (restFreshSinceZero || restAccessRefusedSinceZero)) ||
      retainedZero.devUserId !== devUserId ||
      retainedZero.benchmarkId !== benchmarkId)
  ) {
    setRetainedZero(null);
  }
  const sameRetained = sameRetainedEntry?.members;
  const activeZeroMembers =
    zeroMembers ?? (!enabled && !forceRest && !revocationActive ? sameRetained : undefined);
  if (activeZeroMembers !== undefined) {
    return {
      ...rest,
      data: activeZeroMembers,
      error: null,
      isPending: false,
      isFetching: false,
      fromZero: true as const,
      restFallbackPending: false as const,
    };
  }
  // Fail closed on access refusal so stale cached REST rows never stay visible.
  if (restFallbackActive && restAccessRefusedSinceZero) {
    return {
      ...rest,
      data: undefined,
      isPending: false,
      fromZero: false as const,
      restFallbackPending: false as const,
    };
  }
  // Keep settled Zero rows mounted during a non-access REST fallback (including non-access REST
  // errors) until fresh REST succeeds or access is revoked, keeping selection gated throughout.
  if (restFallbackActive && !revocationActive && !restFreshSinceZero && sameRetained !== undefined) {
    return {
      ...rest,
      data: sameRetained,
      error: restErroredSinceZero ? rest.error : null,
      isPending: false,
      fromZero: false as const,
      restFallbackPending: true as const,
    };
  }
  if (zeroPending || revocationGate.awaitingFreshRest) {
    return {
      ...rest,
      data: undefined,
      error: null,
      isPending: true,
      isFetching: true,
      fromZero: false as const,
      restFallbackPending: false as const,
    };
  }
  if (revocationGate.maskCachedData) {
    return {
      ...rest,
      data: undefined,
      isPending: false,
      fromZero: false as const,
      restFallbackPending: false as const,
    };
  }
  return { ...rest, fromZero: false as const, restFallbackPending: false as const };
}

/** Batched viewer facts for the visible custom member page, caching unrunnable ids in QueryClient
 *  under the `memberCounts` prefix so invalidations or stale refetches refresh them automatically. */
export function useCustomBenchmarkMemberCounts(
  devUserId: string,
  benchmarkId: string,
  taskIds: readonly string[],
  enabled = true,
  membershipKey = "",
) {
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const unrunnableKey = customBenchmarkKeys.memberUnrunnable(devUserId, benchmarkId, membershipKey);
  const unrunnableHash = JSON.stringify(unrunnableKey);
  // Subscribe passively to the shared unrunnable cache so returning to a cached page sees updates.
  const sharedUnrunnable = useQuery<readonly string[]>({
    queryKey: unrunnableKey,
    queryFn: skipToken,
  });
  const pageQuery = useQuery<CustomBenchmarkTaskCounts>({
    queryKey: customBenchmarkKeys.memberCountsForPage(devUserId, benchmarkId, taskIds, membershipKey),
    enabled: enabled && taskIds.length > 0,
    placeholderData: /** Keep same-benchmark unrunnable ids across page flips unless this scope was refused. */ (previousData, previousQuery) =>
      previousQuery?.queryKey[1] === devUserId &&
      previousQuery?.queryKey[2] === benchmarkId &&
      !isQueryAccessRefused(previousQuery) &&
      !isQueryScopeAccessRefused(queryClient, {
        predicate: /** Match member-count page queries for this viewer and benchmark. */ (candidate) =>
          candidate[0] === "custom-benchmarks" &&
          candidate[1] === devUserId &&
          candidate[2] === benchmarkId &&
          candidate[3] === "member-counts" &&
          candidate[4] !== "unrunnable",
      })
        ? previousData
        : undefined,
    queryFn: /** Fetch visible page counts and update the shared unrunnable cache in request order. */ async ({ signal }) => {
      const state = queryClient.getQueryState<readonly string[]>(unrunnableKey);
      const cacheFresh =
        state !== undefined &&
        !state.isInvalidated &&
        state.data !== undefined &&
        Date.now() - state.dataUpdatedAt < UNRUNNABLE_STALE_MS;
      const includeUnrunnable = !cacheFresh;
      const writeOrder = claimUnrunnableOrder(queryClient, unrunnableHash);
      try {
        const result = await fetchCustomBenchmarkTaskCounts(
          benchmarkId,
          taskIds,
          signal,
          includeUnrunnable,
        );
        const missingOnPage = taskIds.filter(
          /** Collect requested visible ids omitted by the API so other pages exclude them too. */
          (id) => !result.items.has(id),
        );
        if (result.unrunnableTaskIds !== null) {
          const nextUnrunnable =
            missingOnPage.length === 0
              ? result.unrunnableTaskIds
              : [...new Set([...result.unrunnableTaskIds, ...missingOnPage])];
          if (isLatestUnrunnableOrder(queryClient, unrunnableHash, writeOrder)) {
            queryClient.setQueryData(unrunnableKey, nextUnrunnable);
          }
          return { ...result, unrunnableTaskIds: nextUnrunnable };
        }
        // Reconcile visible-page readiness and omitted stale ids into the shared unrunnable cache.
        const currentCached = queryClient.getQueryData<readonly string[]>(unrunnableKey) ?? state?.data ?? [];
        const merged = new Set(currentCached);
        for (const id of taskIds) {
          const fact = result.items.get(id);
          if (fact?.runReadiness.runnable) merged.delete(id);
          else merged.add(id);
        }
        const nextUnrunnable = [...merged];
        if (isLatestUnrunnableOrder(queryClient, unrunnableHash, writeOrder)) {
          queryClient.setQueryData(unrunnableKey, nextUnrunnable);
        }
        return { ...result, unrunnableTaskIds: nextUnrunnable };
      } finally {
        releaseUnrunnableOrder(queryClient, unrunnableHash);
      }
    },
  });
  const data = useMemo<CustomBenchmarkTaskCounts | undefined>(
    /** Overlay the live shared unrunnable cache onto cached page counts. */
    () => {
      if (pageQuery.data === undefined) return undefined;
      if (sharedUnrunnable.data !== undefined && !pageQuery.isPlaceholderData) {
        return { ...pageQuery.data, unrunnableTaskIds: [...sharedUnrunnable.data] };
      }
      return pageQuery.data;
    },
    [pageQuery.data, pageQuery.isPlaceholderData, sharedUnrunnable.data],
  );
  return { ...pageQuery, data };
}
