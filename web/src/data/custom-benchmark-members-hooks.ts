"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { accessFailure } from "@/lib/benchmark-query";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroCustomMemberList, useZeroReadRevokedAt, type ZeroCustomMember } from "@/lib/zero-reads";
import { useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import { customBenchmarkKeys } from "./custom-benchmark-keys";
import { zeroPageFacts } from "./canonical-task-page";
import type { BenchmarkTaskCount } from "./dataset-client";
import {
  fetchCustomBenchmarkMembers,
  type CustomBenchmarkMember,
} from "./custom-benchmarks-client";

/** Map one replicated custom member row into the `CustomBenchmarkMember` UI shape. */
function customMemberFromZero(row: ZeroCustomMember, fact: BenchmarkTaskCount): CustomBenchmarkMember {
  return {
    ordinal: row.ordinal,
    runCount: fact.runCount,
    gradedTrialCount: fact.gradedTrialCount,
    canRun: (row.runKeys?.length ?? 0) > 0,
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
) {
  const zero = useZeroCustomMemberList(benchmarkId, enabled);
  const zeroRevoked = isZeroRevoked(zero);
  const providerRevokedAt = useZeroReadRevokedAt();
  const revokedAt = zeroRevoked ? zero.zeroReadRevokedAt : undefined;
  const zeroList =
    zero !== undefined && zero !== ZERO_PENDING && !zeroRevoked ? zero : undefined;
  const zeroPending = zero === ZERO_PENDING;
  const zeroMembers = useMemo(
    /** Map only complete viewer-specific facts from the same replica answer. */
    () => {
      if (zeroList === undefined || zeroList.items.some(/** Absent relations do not establish viewer facts. */ (row) => !Array.isArray(row.runKeys) || !Array.isArray(row.viewerCounts))) return undefined;
      const facts = zeroPageFacts(devUserId, zeroList.items);
      return facts === undefined ? undefined : zeroList.items.map(/** Attach each row's fact. */ (row) => customMemberFromZero(row, facts.get(row.taskId)!));
    },
    [devUserId, zeroList],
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
  const queryClient = useQueryClient();
  const membersKey = customBenchmarkKeys.members(devUserId, benchmarkId);
  const restEnabled = enabled && (zero === undefined || zeroRevoked || zeroIncomplete);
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
  if (wholeMembers !== undefined && zeroKey !== undefined) {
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
    // A reconnect keeps the whole list it had, from Zero or from REST; a first open shows its first page. Either waits with readiness pending until the rest arrive.
    // Review finding (a kept list may be stale), shown invalid: the kept list is what the reader showed until the new whole answer, and with
    // readiness pending nothing can be selected or launched from it before that answer replaces it.
    const kept = revocationActive || accessFailure(rest.error) ? undefined : sameRetained ?? rest.data;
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
  return { ...rest, fromZero: false as const, restFallbackPending: false as const, partial: false };
}
