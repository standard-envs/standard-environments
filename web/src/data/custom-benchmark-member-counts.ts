"use client";

import { useEffect, useState } from "react";

import type { CorpusTask } from "@/data/dataset-client";
import { accessFailure } from "@/lib/benchmark-query";
import { useZeroCustomMemberDocuments } from "@/lib/zero-reads";

import type { CustomBenchmarkMember } from "./custom-benchmarks-client";
import { useCustomBenchmarkMemberCounts } from "./custom-benchmark-members-hooks";

/** Enriched visible-page member row ready for `TaskSetTable` rendering. */
export interface MemberTablePageRow {
  readonly task: CorpusTask;
  readonly runCount: number;
  readonly gradedTrialCount?: number;
  readonly canRun: boolean;
  readonly index: number;
}

/** Orchestrate Zero visible-document warming, batched page counts, readiness gating, and
 *  fallback error handling for `MemberTable` so table rendering stays separate from query state. */
export function useMemberTableCounts({
  active,
  benchmarkId,
  devUserId,
  fromZero,
  readinessPending,
  saved,
  savedKey,
  visibleTaskIds,
  pageStart,
  byId,
  onCountsFallback,
}: {
  active: boolean;
  benchmarkId: string;
  devUserId: string;
  fromZero: boolean;
  readinessPending: boolean;
  saved: readonly string[];
  savedKey: string;
  visibleTaskIds: readonly string[];
  pageStart: number;
  byId: ReadonlyMap<string, CustomBenchmarkMember>;
  onCountsFallback?: () => void;
}) {
  const memberCounts = useCustomBenchmarkMemberCounts(
    devUserId,
    benchmarkId,
    visibleTaskIds,
    active && fromZero && visibleTaskIds.length > 0,
    savedKey,
  );
  // Warm visible-page ready v1 task display projections in Zero while Tasks is shown.
  useZeroCustomMemberDocuments(
    benchmarkId,
    visibleTaskIds,
    active && fromZero && visibleTaskIds.length > 0,
  );
  const countsAccessError =
    fromZero && memberCounts.error && accessFailure(memberCounts.error)
      ? memberCounts.error
      : null;
  const countsNonAccessFailed = fromZero && memberCounts.error !== null && !countsAccessError;
  useEffect(/** Fall back to REST member walks when batched counts hits a non-access error. */ () => {
    if (countsNonAccessFailed) onCountsFallback?.();
  }, [countsNonAccessFailed, onCountsFallback]);

  const countsById = fromZero ? memberCounts.data?.items : undefined;
  const countsSettled =
    memberCounts.data !== undefined &&
    !memberCounts.isPlaceholderData &&
    !memberCounts.isFetching;
  const countsReady =
    !readinessPending && (!fromZero || visibleTaskIds.length === 0 || countsSettled);
  const [countedMembership, setCountedMembership] = useState<ReadonlySet<string>>(
    /** Start with an empty counted-member set until the first counts response settles. */ () => new Set(),
  );
  if (fromZero && countsSettled) {
    const matchesSaved =
      saved.length === countedMembership.size &&
      saved.every(/** Verify every saved member id was covered by the settled counts read. */ (id) => countedMembership.has(id));
    if (!matchesSaved) setCountedMembership(new Set(saved));
  }

  const pageRows: MemberTablePageRow[] = visibleTaskIds.flatMap(
    /** Join each visible task id with its member row and viewer-count facts. */ (id, offset) => {
      const member = byId.get(id);
      if (!member) return [];
      // Omit stale Zero rows absent from a settled counts 200 response rather than showing placeholders.
      if (fromZero && countsReady && !countsById?.has(id)) return [];
      const fact = countsById?.get(id);
      const task: CorpusTask = fact
        ? {
            ...member.task,
            runReadiness: fact.runReadiness,
            ...(fact.sourceBenchmark !== undefined ? { sourceBenchmark: fact.sourceBenchmark } : {}),
            ...(fact.forkOrigin !== undefined ? { forkOrigin: fact.forkOrigin } : {}),
          }
        : member.task;
      return [
        {
          task,
          runCount: fact ? fact.runCount : member.runCount,
          gradedTrialCount: fact ? fact.gradedTrialCount : member.gradedTrialCount,
          canRun: fact ? fact.canRun : member.canRun === true,
          index: pageStart + offset,
        },
      ];
    },
  );

  const visibleSet = new Set(visibleTaskIds);
  const unrunnableSet = new Set(fromZero ? (memberCounts.data?.unrunnableTaskIds ?? []) : []);
  /** True when *id* may enter selection and launch under current Zero/REST readiness state. */
  const isMemberReadinessKnown = (id: string) => {
    if (readinessPending) return false;
    if (!fromZero) return true;
    if (memberCounts.data === undefined) return false;
    if (!countsReady && !countedMembership.has(id)) return false;
    // A visible row absent from a partial 200 counts response stays excluded from select-all too.
    if (visibleSet.has(id) && !countsById?.has(id)) return false;
    return !unrunnableSet.has(id);
  };
  /** True when an unpicked visible row must stay disabled until its page readiness arrives. */
  const isRowSelectionBlocked = (id: string) =>
    readinessPending || (fromZero && (!countsReady || !countsById?.has(id)));

  return {
    countsAccessError,
    countsReady,
    pageRows,
    isMemberReadinessKnown,
    isRowSelectionBlocked,
    /** Retry a failed counts request after an access-error banner. */
    retryCounts: () => void memberCounts.refetch(),
  };
}
