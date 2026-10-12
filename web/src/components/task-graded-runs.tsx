"use client";

import { useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { CompletedRunsTable } from "@/app/(app)/benchmarks/completed-runs-table";
import { GRADED_RESULTS_POLL_INTERVAL_MS } from "@/data/hooks";
import type { TaskRunBatchPage } from "@/data/runs-client";
import { useRuns, useTaskRunBatch } from "@/data/runs-hooks";

const GRADED_RUN_PAGE_SIZE = 20;
const BATCH_GRADED_RUN_PAGE_SIZE = 5;

/** Which task rows show their graded runs, and how each expansion fetches its first page.
 * `gradedTaskIds` are the page's tasks known to have runs; "Show all" batches them. */
export function useGradedRunExpansion(userId: string, gradedTaskIds: readonly string[]) {
  const [expansion, setExpansion] = useState<Map<string, "individual" | "batch">>(
    () => new Map(),
  );
  const allExpanded =
    gradedTaskIds.length > 0 && gradedTaskIds.every((taskId) => expansion.has(taskId));
  const batchTaskIds = gradedTaskIds.filter((taskId) => expansion.get(taskId) === "batch");
  const batchRuns = useTaskRunBatch(userId, batchTaskIds, BATCH_GRADED_RUN_PAGE_SIZE, {
    refetchInterval: GRADED_RESULTS_POLL_INTERVAL_MS,
  });

  /** Opens every graded task's runs in one batch, or closes them all. */
  function toggleAll() {
    setExpansion((current) => {
      const next = new Map(current);
      for (const taskId of gradedTaskIds) {
        if (allExpanded) next.delete(taskId);
        else next.set(taskId, "batch");
      }
      return next;
    });
  }

  /** Opens or closes one task's graded runs. */
  function toggleTask(taskId: string) {
    setExpansion((current) => {
      const next = new Map(current);
      if (next.has(taskId)) next.delete(taskId);
      else next.set(taskId, "individual");
      return next;
    });
  }

  /** The expansion row for a task, or null while it is collapsed. */
  function renderExpansion(taskId: string): ReactNode {
    if (!expansion.has(taskId)) return null;
    return (
      <TaskRunExpansion
        key={`${userId}:${expansion.get(taskId)}`}
        taskId={taskId}
        devUserId={userId}
        batchResult={
          batchTaskIds.includes(taskId)
            ? {
                page: batchRuns.data?.get(taskId),
                unavailable: batchRuns.data === null,
                error: batchRuns.error,
                isFetching: batchRuns.isFetching,
              }
            : undefined
        }
      />
    );
  }

  return {
    allExpanded,
    isExpanded: (taskId: string) => expansion.has(taskId),
    toggleAll,
    toggleTask,
    renderExpansion,
  };
}

/** A task's graded-run count as the toggle for its expansion; unknown counts show a dash. */
export function GradedRunsToggle({
  count,
  expanded,
  onToggle,
}: {
  count: number | undefined;
  expanded: boolean;
  onToggle: () => void;
}) {
  if (count === undefined || count === 0) {
    return expanded ? (
      <button type="button" className="text-left underline decoration-dotted" aria-expanded onClick={onToggle}>
        Hide graded runs
      </button>
    ) : count === 0 ? (
      <span className="text-faint">0 graded runs</span>
    ) : (
      <span className="text-faint">—</span>
    );
  }
  return (
    <button type="button" className="text-left underline decoration-dotted" aria-expanded={expanded} onClick={onToggle}>
      {count} graded {count === 1 ? "run" : "runs"}
    </button>
  );
}

/** One task's completed graded runs, paged; the first page may come from the batch read. */
export function TaskRunExpansion({
  taskId,
  devUserId,
  batchResult,
}: {
  taskId: string;
  devUserId: string;
  batchResult?: {
    page?: TaskRunBatchPage;
    unavailable: boolean;
    error: Error | null;
    isFetching: boolean;
  };
}) {
  const [offset, setOffset] = useState(0);
  const usesBatchPage = batchResult !== undefined && offset === 0;
  const runs = useRuns(devUserId, {
    taskId,
    allVersions: true,
    gradedOnly: true,
    sort: "submitted_at",
    order: "desc",
    limit: GRADED_RUN_PAGE_SIZE,
    offset,
  }, {
    enabled: !usesBatchPage,
    refetchInterval: GRADED_RESULTS_POLL_INTERVAL_MS,
  });
  const error = usesBatchPage ? batchResult.error : runs.error;
  const page = usesBatchPage
    ? batchResult.unavailable
      ? null
      : batchResult.page
    : runs.data;
  const isFetching = usesBatchPage ? batchResult.isFetching : runs.isFetching;
  if (error) return <p role="alert" className="text-err">{error.message}</p>;
  if (page === undefined) return <p className="text-faint">loading…</p>;
  if (page === null) return <p className="text-faint">Graded runs unavailable.</p>;
  const isBatchPage = "hasMore" in page;
  const hasNextPage = isBatchPage
    ? page.hasMore
    : page.offset + page.limit < page.total;
  const pageSummary = isBatchPage
    ? `${page.items.length === 0 ? "0" : `${page.offset + 1}–${page.offset + page.items.length}`}${page.hasMore ? "+" : ""} graded runs`
    : `${page.items.length === 0 ? `0 of ${page.total}` : `${page.offset + 1}–${page.offset + page.items.length} of ${page.total}`} graded runs`;

  return (
    <section className="grid gap-3 font-mono text-[11.5px]" aria-busy={isFetching}>
      <h3 className="section-label">completed graded runs</h3>
      {page.items.length === 0 ? (
        <p className="text-faint">No completed graded runs on this page.</p>
      ) : (
        <CompletedRunsTable
          runs={page.items}
          ariaLabel="Completed graded runs"
          currentTaskId={taskId}
        />
      )}
      <div className="flex items-center gap-3 text-faint">
        <span>{pageSummary}</span>
        <Button size="sm" aria-label="Previous graded runs" disabled={offset === 0 || isFetching}
          onClick={() => setOffset(Math.max(0, offset - page.limit))}>Previous</Button>
        <Button size="sm" aria-label="Next graded runs" disabled={!hasNextPage || isFetching}
          onClick={() => setOffset(offset + page.limit)}>Next</Button>
      </div>
    </section>
  );
}
