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
  const restMembers = useQuery({
    queryKey: ["refinement-eval-tasks", base, benchmarkId, taskOffset],
    enabled: enabled && (zeroMembers === undefined || isZeroRevoked(zeroMembers)),
    queryFn: ({ signal }) => fetchCustomBenchmarkMembers(
      benchmarkId, { offset: taskOffset, limit: EVAL_TASK_PAGE_SIZE }, signal,
    ),
  });
  const members = resolveEvalMembers(zeroMemberPage, zeroMembers === ZERO_PENDING, restMembers);
  const hasNext = members.data !== undefined && (
    zeroMemberPage !== undefined
      ? zeroMemberPage.next !== null
      : taskOffset + EVAL_TASK_PAGE_SIZE < members.data.total
  );
  return {
    members,
    page: pageIndex + 1,
    hasPrevious: taskOffset > 0,
    hasNext,
    /** Reset pagination back to page 1 when the chosen evaluation benchmark changes. */
    reset() {
      setTaskOffset(0);
      setTaskCursors([undefined]);
    },
    /** Step back one page using the already-recorded keyset cursor stack. */
    previous() {
      setTaskOffset((offset) => Math.max(0, offset - EVAL_TASK_PAGE_SIZE));
    },
    /** Advance one page and record the next ordinal cursor for Zero keyset reads. */
    next() {
      const nextCursor = members.data?.next ?? undefined;
      setTaskCursors((current) => {
        const updated = [...current.slice(0, pageIndex + 1)];
        updated[pageIndex + 1] = nextCursor;
        return updated;
      });
      setTaskOffset((offset) => offset + EVAL_TASK_PAGE_SIZE);
    },
  };
}
