"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { fetchCustomBenchmarkMembers } from "@/data/custom-benchmarks-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroCustomMemberPage } from "@/lib/zero-reads";

const EVAL_TASK_PAGE_SIZE = 100;

/** Resolve the evaluation task picker page from Zero, pending state, or REST fallback. */
function resolveEvalMembers(
  zeroPage: { items: readonly { taskId: string; name: string }[]; total: number; next: number | null } | undefined,
  zeroPending: boolean,
  rest: {
    data?: { items: readonly { task: { id: string; name: string } }[]; total: number };
    isFetching: boolean;
    error: Error | null;
  },
) {
  if (zeroPage !== undefined) {
    return {
      data: {
        items: zeroPage.items.map((row) => ({ task: { id: row.taskId, name: row.name } })),
        total: zeroPage.total,
        next: zeroPage.next,
      },
      isFetching: false,
      error: null as Error | null,
    };
  }
  if (zeroPending) {
    return { data: undefined, isFetching: true, error: null as Error | null };
  }
  return {
    data: rest.data
      ? { items: rest.data.items, total: rest.data.total, next: null as number | null }
      : undefined,
    isFetching: rest.isFetching,
    error: rest.error,
  };
}

/** Page custom benchmark evaluation tasks from Zero with keyset cursors and REST fallback. */
export function useRefinementEvalMembers(base: string, benchmarkId: string, enabled: boolean) {
  const [taskOffset, setTaskOffset] = useState(0);
  const [taskCursors, setTaskCursors] = useState<readonly (number | undefined)[]>([undefined]);
  const [zeroActive, setZeroActive] = useState(false);
  const pageIndex = Math.floor(taskOffset / EVAL_TASK_PAGE_SIZE);
  const pageCursor = taskCursors[pageIndex];
  const hasZeroCursor = pageIndex === 0 || pageCursor !== undefined;
  const zeroMembers = useZeroCustomMemberPage(
    benchmarkId && hasZeroCursor
      ? { benchmarkId, after: pageCursor, limit: EVAL_TASK_PAGE_SIZE }
      : undefined,
    enabled && hasZeroCursor,
  );
  const zeroMemberPage =
    zeroMembers !== undefined && zeroMembers !== ZERO_PENDING && !isZeroRevoked(zeroMembers)
      ? zeroMembers
      : undefined;
  const fallingBackToRest =
    enabled && (zeroMembers === undefined || isZeroRevoked(zeroMembers));
  // Reset to REST page 1 when Zero disconnects or revokes mid-pagination so offsets never mix
  // with Zero ordinal cursors across a changed member list.
  const needsRestReset =
    zeroActive && fallingBackToRest && (taskOffset > 0 || taskCursors.length > 1);
  if (zeroMemberPage !== undefined && !zeroActive) {
    setZeroActive(true);
  } else if (zeroActive && fallingBackToRest) {
    setZeroActive(false);
    if (taskOffset > 0 || taskCursors.length > 1) {
      setTaskOffset(0);
      setTaskCursors([undefined]);
    }
  }
  const effectiveOffset = needsRestReset ? 0 : taskOffset;
  const effectivePageIndex = Math.floor(effectiveOffset / EVAL_TASK_PAGE_SIZE);
  const restMembers = useQuery({
    queryKey: ["refinement-eval-tasks", base, benchmarkId, effectiveOffset],
    enabled: fallingBackToRest,
    queryFn: /** Read one REST fallback page of custom benchmark members. */ ({ signal }) =>
      fetchCustomBenchmarkMembers(
        benchmarkId,
        { offset: effectiveOffset, limit: EVAL_TASK_PAGE_SIZE },
        signal,
      ),
  });
  const members = resolveEvalMembers(zeroMemberPage, zeroMembers === ZERO_PENDING, restMembers);
  const hasNext = members.data !== undefined && (
    zeroMemberPage !== undefined
      ? zeroMemberPage.next !== null
      : effectiveOffset + EVAL_TASK_PAGE_SIZE < members.data.total
  );
  return {
    members,
    page: effectivePageIndex + 1,
    hasPrevious: effectiveOffset > 0,
    hasNext,
    /** Reset pagination back to page 1 when the chosen evaluation benchmark changes. */
    reset() {
      setTaskOffset(0);
      setTaskCursors([undefined]);
      setZeroActive(false);
    },
    /** Step back one page using the already-recorded keyset cursor stack. */
    previous() {
      setTaskOffset((offset) => Math.max(0, offset - EVAL_TASK_PAGE_SIZE));
    },
    /** Advance one page and record the next ordinal cursor for Zero keyset reads. */
    next() {
      const nextCursor = members.data?.next ?? undefined;
      setTaskCursors((current) => {
        const updated = [...current.slice(0, effectivePageIndex + 1)];
        updated[effectivePageIndex + 1] = nextCursor;
        return updated;
      });
      setTaskOffset((offset) => offset + EVAL_TASK_PAGE_SIZE);
    },
  };
}
