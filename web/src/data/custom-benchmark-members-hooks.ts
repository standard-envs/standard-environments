"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroCustomMemberList, type ZeroCustomMember } from "@/lib/zero-reads";

import {
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarkTaskCounts,
  type CustomBenchmarkMember,
  type CustomBenchmarkTaskCounts,
} from "./custom-benchmarks-client";
import { customBenchmarkKeys } from "./custom-benchmarks-hooks";

/** Stale threshold matching QueryClient default so stale refetches revalidate unrunnable ids. */
const UNRUNNABLE_STALE_MS = 30_000;

let nextUnrunnableOrder = 0;
const latestUnrunnableOrder = new WeakMap<object, Map<string, number>>();

/** Track the newest write order per `(QueryClient, unrunnableKey)` so overlapping scans never clobber newer data. */
function claimUnrunnableOrder(client: object, keyHash: string): number {
  let byKey = latestUnrunnableOrder.get(client);
  if (!byKey) {
    byKey = new Map();
    latestUnrunnableOrder.set(client, byKey);
  }
  const order = ++nextUnrunnableOrder;
  byKey.set(keyHash, order);
  return order;
}

/** Return true when *order* is still the latest started counts write for `(client, keyHash)`. */
function isLatestUnrunnableOrder(client: object, keyHash: string, order: number): boolean {
  return latestUnrunnableOrder.get(client)?.get(keyHash) === order;
}

/** Map one replicated custom member row into the `CustomBenchmarkMember` UI shape. */
export function customMemberFromZero(row: ZeroCustomMember): CustomBenchmarkMember {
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
  const zeroList =
    !forceRest && zero !== undefined && zero !== ZERO_PENDING && !zeroRevoked
      ? zero
      : undefined;
  const zeroPending = !forceRest && zero === ZERO_PENDING;
  const restEnabled = enabled && (forceRest || zero === undefined || zeroRevoked);
  const rest = useQuery({
    queryKey: customBenchmarkKeys.members(devUserId, benchmarkId),
    enabled: restEnabled,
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
  const zeroMembers = useMemo(
    /** Map replicated Zero member rows into `CustomBenchmarkMember` objects. */
    () => (zeroList === undefined ? undefined : zeroList.items.map(customMemberFromZero)),
    [zeroList],
  );
  const zeroKey =
    zeroList === undefined
      ? undefined
      : `${devUserId}|${benchmarkId}|${zeroList.total}|${zeroList.items.map(/** Fingerprint one member row for stable retention. */ (r) => `${r.ordinal}:${r.taskId}:${r.digest}:${r.title}:${r.state}`).join(",")}`;
  // Retain settled Zero rows while the Tasks tab is hidden so MemberTable keeps unsaved drafts.
  const [retainedZero, setRetainedZero] = useState<{
    key: string;
    devUserId: string;
    benchmarkId: string;
    members: CustomBenchmarkMember[];
  } | null>(null);
  const restFallbackActive = forceRest || (enabled && zero === undefined);
  if (zeroMembers !== undefined && zeroKey !== undefined) {
    if (retainedZero?.key !== zeroKey) {
      setRetainedZero({ key: zeroKey, devUserId, benchmarkId, members: zeroMembers });
    }
  } else if (
    retainedZero !== null &&
    (zeroRevoked ||
      (restFallbackActive && (rest.data !== undefined || rest.error !== null)) ||
      retainedZero.devUserId !== devUserId ||
      retainedZero.benchmarkId !== benchmarkId)
  ) {
    setRetainedZero(null);
  }
  const sameRetained =
    retainedZero?.devUserId === devUserId && retainedZero.benchmarkId === benchmarkId
      ? retainedZero.members
      : undefined;
  const activeZeroMembers =
    zeroMembers ?? (!enabled && !forceRest && !zeroRevoked ? sameRetained : undefined);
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
  // Keep settled Zero rows mounted during a non-access REST fallback (counts error or disconnect)
  // until REST answers or fails, while signalling `restFallbackPending` so selection stays gated.
  if (
    restFallbackActive &&
    !zeroRevoked &&
    rest.data === undefined &&
    !rest.error &&
    sameRetained !== undefined
  ) {
    return {
      ...rest,
      data: sameRetained,
      isPending: false,
      fromZero: false as const,
      restFallbackPending: true as const,
    };
  }
  if (zeroPending) {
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
  const unrunnableKey = customBenchmarkKeys.memberUnrunnable(devUserId, benchmarkId, membershipKey);
  const unrunnableHash = JSON.stringify(unrunnableKey);
  return useQuery<CustomBenchmarkTaskCounts>({
    queryKey: customBenchmarkKeys.memberCountsForPage(devUserId, benchmarkId, taskIds, membershipKey),
    enabled: enabled && taskIds.length > 0,
    placeholderData: /** Keep same-benchmark unrunnable ids across page flips. */ (previousData, previousQuery) =>
      previousQuery?.queryKey[1] === devUserId && previousQuery?.queryKey[2] === benchmarkId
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
      const result = await fetchCustomBenchmarkTaskCounts(
        benchmarkId,
        taskIds,
        signal,
        includeUnrunnable,
      );
      if (result.unrunnableTaskIds !== null) {
        if (isLatestUnrunnableOrder(queryClient, unrunnableHash, writeOrder)) {
          queryClient.setQueryData(unrunnableKey, result.unrunnableTaskIds);
        }
        return result;
      }
      // Reconcile fresh visible-page readiness into the latest cached benchmark-wide unrunnable list.
      const currentCached = queryClient.getQueryData<readonly string[]>(unrunnableKey) ?? state?.data ?? [];
      const merged = new Set(currentCached);
      for (const [id, fact] of result.items) {
        if (fact.runReadiness.runnable) merged.delete(id);
        else merged.add(id);
      }
      const nextUnrunnable = [...merged];
      if (isLatestUnrunnableOrder(queryClient, unrunnableHash, writeOrder)) {
        queryClient.setQueryData(unrunnableKey, nextUnrunnable);
      }
      return { ...result, unrunnableTaskIds: nextUnrunnable };
    },
  });
}
