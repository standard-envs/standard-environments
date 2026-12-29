"use client";

import { hashKey, type QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { accessFailure } from "@/lib/benchmark-query";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { DEFAULT_MEMBER_PAGE_SIZE } from "@/lib/zero-custom-members";
import { isZeroRevoked, useZeroCustomMemberForkFacts, useZeroCustomMemberList, useZeroReadRevokedAt, type ZeroCustomMember } from "@/lib/zero-reads";
import { useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import { customBenchmarkKeys } from "./custom-benchmark-keys";
import { resolveForkFact, zeroPageFacts } from "./canonical-task-page";
import type { BenchmarkTaskCount } from "./dataset-client";
import {
  fetchCustomBenchmarkMembers,
  type CustomBenchmarkMember,
} from "./custom-benchmarks-client";

/** Map one replicated custom member row into the `CustomBenchmarkMember` UI shape. */
function customMemberFromZero(
  row: ZeroCustomMember,
  fact: BenchmarkTaskCount,
  forkFactsPending: boolean,
): CustomBenchmarkMember {
  return {
    ordinal: row.ordinal,
    runCount: fact.runCount,
    gradedTrialCount: fact.gradedTrialCount,
    canRun: (row.runKeys?.length ?? 0) > 0,
    ...(forkFactsPending ? { forkFactsPending: true } : {}),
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
      runReadiness: fact.runReadiness,
      sourceBenchmark: fact.sourceBenchmark,
      forkOrigin: fact.forkOrigin,
    },
  };
}

/** Every member in saved order from Zero when live, falling back to REST page walks. `restFallbackPending`: rows not yet
 *  confirmed, so selection, launch and Task QA wait; `partial`: only a first page, so editing and the pager's total wait too. */
export function useCustomBenchmarkMembers(
  devUserId: string,
  benchmarkId: string,
  enabled = true,
  options?: { readonly visibleTaskIds?: readonly string[]; readonly forkFactsEnabled?: boolean },
) {
  const zero = useZeroCustomMemberList(benchmarkId, enabled);
  const zeroListRevoked = isZeroRevoked(zero);
  const providerRevokedAt = useZeroReadRevokedAt();
  const zeroList =
    zero !== undefined && zero !== ZERO_PENDING && !zeroListRevoked ? zero : undefined;
  const zeroPending = zero === ZERO_PENDING;
  const baseFacts = useMemo(
    /** Validate counts, readiness, and run keys without requiring inline fork facts. */
    () => {
      if (zeroList === undefined || zeroList.items.some(/** Absent relations do not establish viewer facts. */ (row) => !Array.isArray(row.runKeys) || !Array.isArray(row.viewerCounts))) return undefined;
      return zeroPageFacts(devUserId, zeroList.items, { requireForkFacts: false });
    },
    [devUserId, zeroList],
  );
  const forkFactsEnabled = options?.forkFactsEnabled ?? true;
  const visibleForkTaskIds = useMemo(
    /** Fork task ids on the active table page, defaulting to the first page before the table mounts. */
    () => {
      if (!enabled || !forkFactsEnabled || zeroList === undefined || baseFacts === undefined) return [];
      const forkIds = new Set(
        zeroList.items
          .filter(/** Select fork member rows. */ (row) => row.forkedFromDigest !== undefined && row.forkedFromDigest !== null)
          .map(/** Extract task id. */ (row) => row.taskId),
      );
      if (forkIds.size === 0) return [];
      const pageIds = options?.visibleTaskIds ?? zeroList.items.slice(0, DEFAULT_MEMBER_PAGE_SIZE).map(/** Extract task id. */ (row) => row.taskId);
      return pageIds.filter(/** Keep only forks on the visible page. */ (id) => forkIds.has(id));
    },
    [enabled, forkFactsEnabled, zeroList, baseFacts, options?.visibleTaskIds],
  );
  const forkFactsQuery = useZeroCustomMemberForkFacts(
    benchmarkId,
    visibleForkTaskIds,
    enabled && forkFactsEnabled && visibleForkTaskIds.length > 0,
  );
  const forkFactsRevoked = isZeroRevoked(forkFactsQuery);
  const forkFactsPending = visibleForkTaskIds.length > 0 && forkFactsQuery === ZERO_PENDING;
  const zeroRevoked = zeroListRevoked || forkFactsRevoked;
  const revokedAt = zeroListRevoked && forkFactsRevoked
    ? Math.max(zero.zeroReadRevokedAt, forkFactsQuery.zeroReadRevokedAt)
    : zeroListRevoked
      ? zero.zeroReadRevokedAt
      : forkFactsRevoked
        ? forkFactsQuery.zeroReadRevokedAt
        : undefined;
  const resolvedVisibleForkFacts = useMemo(
    /** Validate ready viewer-scoped fork facts for every visible fork; undefined triggers REST fallback. */
    () => {
      if (visibleForkTaskIds.length === 0) return new Map<string, { readonly sourceBenchmark: string | null; readonly forkOrigin: CustomBenchmarkMember["task"]["forkOrigin"] }>();
      if (forkFactsQuery === ZERO_PENDING) return "pending" as const;
      if (!Array.isArray(forkFactsQuery)) return undefined;
      const byTaskId = new Map(forkFactsQuery.map(/** Index fork-fact rows by task id. */ (row) => [row.taskId, row]));
      const resolved = new Map<string, { readonly sourceBenchmark: string | null; readonly forkOrigin: CustomBenchmarkMember["task"]["forkOrigin"] }>();
      for (const taskId of visibleForkTaskIds) {
        const fact = resolveForkFact(devUserId, byTaskId.get(taskId)?.forkFacts);
        if (fact === undefined) return undefined;
        resolved.set(taskId, fact);
      }
      return resolved;
    },
    [devUserId, visibleForkTaskIds, forkFactsQuery],
  );
  const zeroMembers = useMemo(
    /** Merge complete member facts with visible-page fork facts, keeping pending forks distinct from known nulls. */
    () => {
      if (zeroList === undefined || baseFacts === undefined || resolvedVisibleForkFacts === undefined) return undefined;
      const resolvedMap = resolvedVisibleForkFacts === "pending" ? undefined : resolvedVisibleForkFacts;
      return zeroList.items.map(/** Attach each row's counts, readiness, and visible fork facts. */ (row) => {
        const base = baseFacts.get(row.taskId)!;
        const isFork = row.forkedFromDigest !== undefined && row.forkedFromDigest !== null;
        if (!isFork) return customMemberFromZero(row, base, false);
        const resolved = resolvedMap?.get(row.taskId);
        if (resolved !== undefined) {
          return customMemberFromZero(row, { ...base, sourceBenchmark: resolved.sourceBenchmark, forkOrigin: resolved.forkOrigin }, false);
        }
        return customMemberFromZero(row, { ...base, sourceBenchmark: undefined, forkOrigin: undefined }, true);
      });
    },
    [zeroList, baseFacts, resolvedVisibleForkFacts],
  );
  const zeroIncomplete = zeroList !== undefined && zeroMembers === undefined;
  // A first page shows read-only and is never retained, so a reconnect's first window cannot replace a whole list.
  const partialMembers = zeroList?.partial ? zeroMembers : undefined;
  const wholeMembers = zeroList?.partial ? undefined : zeroMembers;
  const zeroKey = useMemo(
    /** Keep the retained-row identity stable while the same member facts re-render. */
    () => wholeMembers === undefined ? undefined : JSON.stringify([devUserId, benchmarkId, wholeMembers]),
    [devUserId, benchmarkId, wholeMembers],
  );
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
  // Keep prior whole REST rows pending across a partial Zero window and handoff back to REST.
  const [pendingRest, setPendingRest] = useState<{ devUserId: string; benchmarkId: string; restSuccessCount: number; restErrorUpdateCount: number } | null>(null);
  const samePendingRestEntry = pendingRest?.devUserId === devUserId && pendingRest.benchmarkId === benchmarkId ? pendingRest : undefined;
  const queryClient = useQueryClient();
  const membersKey = customBenchmarkKeys.members(devUserId, benchmarkId);
  const membersKeyHash = hashKey(membersKey);
  const [restSuccess, setRestSuccess] = useState<{ client: QueryClient; keyHash: string; count: number }>({
    client: queryClient,
    keyHash: membersKeyHash,
    count: 0,
  });
  if (restSuccess.client !== queryClient || restSuccess.keyHash !== membersKeyHash) {
    setRestSuccess({ client: queryClient, keyHash: membersKeyHash, count: 0 });
  }
  const restSuccessCount =
    restSuccess.client === queryClient && restSuccess.keyHash === membersKeyHash ? restSuccess.count : 0;
  useEffect(
    /** Count non-manual REST successes for this client and exact member key while mounted. */ () =>
      queryClient.getQueryCache().subscribe(
        /** Increment on non-manual member query successes matching this key hash. */ (event) => {
          if (
            event.type === "updated" &&
            event.action.type === "success" &&
            !event.action.manual &&
            event.query.queryHash === membersKeyHash
          ) {
            setRestSuccess((prev) => ({
              client: queryClient,
              keyHash: membersKeyHash,
              count: prev.client === queryClient && prev.keyHash === membersKeyHash ? prev.count + 1 : 1,
            }));
          }
        },
      ),
    [queryClient, membersKeyHash],
  );
  const restEnabled = enabled && (zero === undefined || zeroRevoked || zeroIncomplete);
  const revocationResetting = useZeroRevocationReset(membersKey, revokedAt);
  const revocationActive = zeroRevoked || providerRevokedAt !== undefined || revocationResetting;
  const rest = useQuery({
    queryKey: membersKey,
    enabled: restEnabled && !revocationResetting,
    // Force a fresh REST read when falling back from Zero, confirming partial-kept REST, or after revocation.
    staleTime: sameRetainedEntry !== undefined || samePendingRestEntry !== undefined || revocationActive ? 0 : undefined,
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
  const restFallbackActive = enabled && (zero === undefined || zeroIncomplete);
  const restFreshSinceZero =
    sameRetainedEntry === undefined
      ? rest.data !== undefined
      : rest.data !== undefined && restDataUpdateCount > sameRetainedEntry.restDataUpdateCount;
  const restErroredSinceZero =
    sameRetainedEntry === undefined
      ? rest.error !== null
      : rest.error !== null && rest.errorUpdateCount > sameRetainedEntry.restErrorUpdateCount;
  const restAccessRefusedSinceZero = restErroredSinceZero && accessFailure(rest.error);
  const restFreshSincePartial = samePendingRestEntry !== undefined && rest.data !== undefined && restSuccessCount > samePendingRestEntry.restSuccessCount;
  const restErroredSincePartial = samePendingRestEntry !== undefined && rest.error !== null && rest.errorUpdateCount > samePendingRestEntry.restErrorUpdateCount;
  if (wholeMembers !== undefined && !forkFactsPending && zeroKey !== undefined) {
    if (
      retainedZero?.key !== zeroKey ||
      retainedZero.restDataUpdateCount !== restDataUpdateCount ||
      retainedZero.restErrorUpdateCount !== rest.errorUpdateCount
    ) {
      setRetainedZero({
        key: zeroKey,
        devUserId,
        benchmarkId,
        members: wholeMembers,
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
  const keptRest = revocationActive || revocationGate.maskCachedData || accessFailure(rest.error) ? undefined : rest.data;
  const keptRestDuringPartial = partialMembers !== undefined && sameRetained === undefined && keptRest !== undefined;
  if (keptRestDuringPartial) {
    if (pendingRest?.devUserId !== devUserId || pendingRest.benchmarkId !== benchmarkId || pendingRest.restSuccessCount !== restSuccessCount || pendingRest.restErrorUpdateCount !== rest.errorUpdateCount) {
      setPendingRest({ devUserId, benchmarkId, restSuccessCount, restErrorUpdateCount: rest.errorUpdateCount });
    }
  } else if (
    pendingRest !== null &&
    (wholeMembers !== undefined || revocationActive || revocationGate.maskCachedData || rest.data === undefined ||
      (restFallbackActive && (restFreshSincePartial || restAccessRefusedSinceZero)) ||
      pendingRest.devUserId !== devUserId || pendingRest.benchmarkId !== benchmarkId)
  ) {
    setPendingRest(null);
  }
  const activeZeroMembers =
    wholeMembers ?? (!enabled && !revocationActive ? sameRetained : undefined);
  if (activeZeroMembers !== undefined) {
    return {
      ...rest,
      data: activeZeroMembers,
      error: null,
      isPending: false,
      isFetching: false,
      fromZero: true as const,
      restFallbackPending: false as const,
      partial: false,
    };
  }
  if (partialMembers !== undefined) {
    // A reconnect keeps the whole list (Zero or REST) with edits on; selection, launch and Task QA
    // wait (`restFallbackPending: true`) through partial windows and any handoff back to REST.
    const kept = revocationActive || accessFailure(rest.error) ? undefined : sameRetained ?? keptRest;
    return {
      ...rest,
      data: kept ?? partialMembers,
      error: null,
      isPending: false,
      isFetching: false,
      fromZero: true as const,
      restFallbackPending: true as const,
      partial: kept === undefined,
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
      partial: false,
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
      partial: false,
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
      partial: false,
    };
  }
  if (revocationGate.maskCachedData) {
    return {
      ...rest,
      data: undefined,
      isPending: false,
      fromZero: false as const,
      restFallbackPending: false as const,
      partial: false,
    };
  }
  // Keep prior whole REST rows mounted (edits stay on) while selection, launch and Task QA
  // wait across a handoff back to REST until fresh REST confirms them or whole Zero replaces them.
  if ((restFallbackActive || !enabled) && !revocationActive && !restFreshSincePartial && samePendingRestEntry !== undefined && rest.data !== undefined) {
    return { ...rest, data: rest.data, error: restErroredSincePartial ? rest.error : null, isPending: false, fromZero: false as const, restFallbackPending: true as const, partial: false };
  }
  return { ...rest, fromZero: false as const, restFallbackPending: false as const, partial: false };
}
