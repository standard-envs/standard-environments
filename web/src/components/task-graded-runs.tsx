"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";

import { FourRowScroll } from "@/components/four-row-scroll";
import { Button } from "@/components/ui/button";
import { CompletedRunsTable } from "@/app/(app)/benchmarks/completed-runs-table";
import {
  configurationTotalKey, fetchTaskRunBatch, type ConfigurationTotal, type TaskRunBatchPage,
} from "@/data/runs-client";
import { useTaskRunBatch } from "@/data/runs-hooks";
import { createTaskRunPageLoader, type TaskRunPageLoader } from "@/data/task-run-page-loader";
import { ScoresStatus } from "@/components/scores-status";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

const GRADED_RUN_PAGE_SIZE = 20;
const MAX_BATCH_GRADED_RUN_ROWS = 2_500;

/** Batch the first pages of all expanded tasks, including individually opened rows.
 * `gradedTaskIds` are the page's tasks known to have runs for "Show all". */
export function useGradedRunExpansion(
  userId: string, gradedTaskIds: readonly string[], visibleTaskIds: readonly string[],
  active = true,
) {
  const [expansion, setExpansion] = useState<Set<string>>(() => new Set());
  const [pageLoader, setPageLoader] = useState(() => ({ userId, load: createTaskRunPageLoader() }));
  if (pageLoader.userId !== userId) {
    setPageLoader({ userId, load: createTaskRunPageLoader() });
  }
  const allExpanded =
    gradedTaskIds.length > 0 && gradedTaskIds.every((taskId) => expansion.has(taskId));
  const batchTaskIds = visibleTaskIds.filter((taskId) => expansion.has(taskId)).sort();
  const batchPageSize = Math.min(
    GRADED_RUN_PAGE_SIZE, Math.floor(MAX_BATCH_GRADED_RUN_ROWS / Math.max(1, batchTaskIds.length)),
  );
  const batchRuns = useTaskRunBatch(userId, batchTaskIds, batchPageSize, {
    live: true,
    enabled: active,
  });

  /** Opens every graded task's runs in one batch, or closes every visible expansion. */
  function toggleAll() {
    setExpansion((current) => {
      const next = new Set(current);
      for (const taskId of allExpanded ? visibleTaskIds : gradedTaskIds) {
        if (allExpanded) next.delete(taskId);
        else next.add(taskId);
      }
      return next;
    });
  }

  /** Opens or closes one task's graded runs. */
  function toggleTask(taskId: string) {
    setExpansion((current) => {
      const next = new Set(current);
      if (next.has(taskId)) next.delete(taskId);
      else next.add(taskId);
      return next;
    });
  }

  /** The expansion row for a task, or null while it is collapsed. */
  function renderExpansion(taskId: string): ReactNode {
    if (!expansion.has(taskId)) return null;
    return (
      <TaskRunExpansion
        key={`${userId}:${taskId}`}
        taskId={taskId}
        devUserId={userId}
        active={active}
        loadPage={pageLoader.load}
        batchResult={{
          page: batchRuns.data?.get(taskId),
          unavailable: batchRuns.data === null,
          error: batchRuns.error,
          updatedAt: batchRuns.dataUpdatedAt,
          retry: batchRuns.refetch,
        }}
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

/** A task's graded-trial count as the toggle for its expansion; unknown counts show a dash. */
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
      <button type="button" className="text-left underline decoration-dotted" aria-expanded aria-label="Hide graded trials" onClick={onToggle}>
        Hide
      </button>
    ) : count === 0 ? (
      <span className="text-faint" aria-label="0 graded trials">0</span>
    ) : (
      <span className="text-faint">—</span>
    );
  }
  return (
    <button type="button" className="text-left underline decoration-dotted" aria-expanded={expanded} aria-label={`${count} graded ${count === 1 ? "trial" : "trials"}`} onClick={onToggle}>
      {count}
    </button>
  );
}

/** One task's graded runs, loaded as the user scrolls through its expansion. */
export function TaskRunExpansion({
  taskId,
  devUserId,
  batchResult,
  loadPage,
  active = true,
}: {
  taskId: string;
  devUserId: string;
  loadPage?: TaskRunPageLoader;
  active?: boolean;
  batchResult?: {
    page?: TaskRunBatchPage;
    unavailable: boolean;
    error: Error | null;
    updatedAt?: number;
    retry?: () => unknown;
  };
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const [loadAllRounds, setLoadAllRounds] = useState(false);
  const sentinel = useRef<HTMLDivElement>(null);
  const previousBatch = useRef({ page: batchResult?.page, updatedAt: batchResult?.updatedAt });
  const scrollKey = ["runs", "task-scroll", devUserId, taskId, batchResult !== undefined];
  const runs = useInfiniteQuery({
    queryKey: scrollKey,
    initialPageParam: 0,
    /** Reuse the batch first page, then fetch older graded runs by offset. */
    queryFn: async ({ pageParam, signal }): Promise<TaskRunBatchPage | null> => {
      if (pageParam === 0 && batchResult) return batchResult.page ?? null;
      const page = loadPage
        ? await loadPage(taskId, GRADED_RUN_PAGE_SIZE, signal, pageParam)
        : (await fetchTaskRunBatch(
            [taskId], GRADED_RUN_PAGE_SIZE, signal, pageParam,
          ))?.get(taskId);
      if (!page && pageParam > 0) throw new Error("Graded runs unavailable.");
      return page ?? null;
    },
    /** Continue at the next offset only while the last page reports more runs. */
    getNextPageParam: (page) => {
      if (!page || page.items.length === 0) return undefined;
      return page.hasMore ? page.offset + page.limit : undefined;
    },
    enabled: active && (!batchResult || batchResult.page !== undefined),
  });
  // Every loaded page re-reads as the viewer's runs finish or go, and while scores are stored;
  // a batch-fed expansion follows its batch instead.
  const storing = runs.data?.pages.some((page) => page?.scoresUpdating) ?? false;
  useLiveSubjects([!batchResult && active && liveSubject.userRuns(devUserId),
    !batchResult && active && storing && liveSubject.scores], scrollKey);
  const { refetch, fetchNextPage, hasNextPage, isFetching, isError } = runs;

  useEffect(() => {
    if (active && batchResult?.page && (previousBatch.current.page !== batchResult.page
      || previousBatch.current.updatedAt !== batchResult.updatedAt)) {
      previousBatch.current = { page: batchResult.page, updatedAt: batchResult.updatedAt };
      void refetch({ cancelRefetch: false });
    }
  }, [active, batchResult?.page, batchResult?.updatedAt, refetch]);

  useEffect(() => {
    if (!active || !viewport.current || !sentinel.current || !hasNextPage || isFetching || isError) return;
    if (typeof IntersectionObserver === "undefined") {
      if (viewport.current.clientHeight > 0
        && viewport.current.scrollHeight <= viewport.current.clientHeight) {
        void fetchNextPage({ cancelRefetch: false });
      }
      return;
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) void fetchNextPage({ cancelRefetch: false });
    }, { root: viewport.current, rootMargin: "0px 0px 100px 0px" });
    observer.observe(sentinel.current);
    return () => observer.disconnect();
  }, [active, fetchNextPage, hasNextPage, isFetching, isError]);

  /** Drain older history serially after a trial disclosure opens, stopping on an error. */
  useEffect(() => {
    if (active && loadAllRounds && hasNextPage && !isFetching && !isError) {
      void fetchNextPage({ cancelRefetch: false });
    }
  }, [active, loadAllRounds, hasNextPage, isFetching, isError, fetchNextPage]);

  const pages = runs.data?.pages;
  const error = batchResult?.error ?? runs.error;
  if (error && !pages) return <p role="alert" className="text-err">{error.message}</p>;
  if (batchResult?.unavailable || pages?.[0] === null) {
    return <p className="text-faint">Graded runs unavailable.</p>;
  }
  if (!pages) return <p className="text-faint">loading…</p>;
  const items = Array.from(new Map(pages.flatMap((page) => page?.items ?? [])
    .map((run) => [run.jobId, run])).values());
  const loaded = pages.filter((page): page is TaskRunBatchPage => page !== null);
  // Every page totals the same runs; a later page only adds configurations.
  const totals = new Map<string, ConfigurationTotal>(loaded.flatMap((page) => page.configurations
    .map((total) => [configurationTotalKey(total.taskId, total.configurationDigest), total] as const)));
  const gradeCounts = Object.assign({}, ...loaded.map((page) => page.gradeCounts)) as Record<string, number>;
  const updating = loaded.some((page) => page.scoresUpdating);
  const stale = loaded.some((page) => page.scoresStale);

  return (
    <section className="grid gap-3 font-mono text-[11.5px]" aria-busy={isFetching}>
      <h3 className="section-label">graded runs</h3>
      <ScoresStatus updating={updating} stale={stale} />
      <FourRowScroll
        viewportRef={viewport}
        label={`Graded runs for task ${taskId}`}
        onScroll={(event) => {
          const element = event.currentTarget;
          if (element.scrollHeight - element.scrollTop - element.clientHeight <= 100
            && active && hasNextPage && !isFetching && !isError) void fetchNextPage({ cancelRefetch: false });
        }}
      >
        {items.length === 0 ? (
          <p className="text-faint">No graded runs.</p>
        ) : (
          <CompletedRunsTable runs={items} ariaLabel="Graded runs" showVersion scrollContained groupRounds active={active}
            totals={totals} gradeCounts={gradeCounts} onShowAllRounds={() => setLoadAllRounds(true)} />
        )}
        <div ref={sentinel} aria-hidden="true" className="h-px" />
        {runs.isFetchingNextPage && <p role="status" className="text-faint">Loading older runs…</p>}
        {error && (
          <div role="alert" className="text-err">
            <span>{error.message}</span>
            <Button size="sm" disabled={isFetching} onClick={() => {
              if (batchResult?.error) { void batchResult.retry?.(); return; }
              void (runs.isFetchNextPageError ? fetchNextPage({ cancelRefetch: false }) : refetch());
            }}>Retry</Button>
          </div>
        )}
      </FourRowScroll>
    </section>
  );
}
