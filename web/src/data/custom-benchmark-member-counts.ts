"use client";

import type { CorpusTask } from "@/data/dataset-client";
import type { CustomBenchmarkMember } from "./custom-benchmarks-client";

/** Enriched visible-page member row ready for `TaskSetTable` rendering. */
export interface MemberTablePageRow {
  readonly task: CorpusTask;
  readonly runCount: number;
  readonly gradedTrialCount?: number;
  readonly canRun: boolean;
  readonly forkFactsPending?: boolean;
  readonly index: number;
}

/** Render stored member facts and gate selection while REST fallback is pending. */
export function useMemberTableCounts({
  fromZero,
  readinessPending,
  visibleTaskIds,
  pageStart,
  byId,
}: {
  fromZero: boolean;
  readinessPending: boolean;
  visibleTaskIds: readonly string[];
  pageStart: number;
  byId: ReadonlyMap<string, CustomBenchmarkMember>;
}) {
  const pageRows: MemberTablePageRow[] = visibleTaskIds.flatMap(
    /** Read each visible task from its authorized member row. */ (id, offset) => {
      const member = byId.get(id);
      return member ? [{
        task: member.task,
        runCount: member.runCount,
        gradedTrialCount: member.gradedTrialCount,
        canRun: member.canRun === true,
        forkFactsPending: member.forkFactsPending,
        index: pageStart + offset,
      }] : [];
    },
  );
  /** A replica member is selectable only when its stored readiness permits it. */
  const isMemberReadinessKnown = (id: string) => {
    if (readinessPending) return false;
    if (!fromZero) return true;
    return byId.get(id)?.task.runReadiness?.runnable === true;
  };
  /** Block rows until a fresh authorized fallback has settled. */
  const isRowSelectionBlocked = (id: string) => readinessPending || (fromZero && !byId.has(id));

  return {
    countsReady: !readinessPending,
    pageRows,
    isMemberReadinessKnown,
    isRowSelectionBlocked,
  };
}
