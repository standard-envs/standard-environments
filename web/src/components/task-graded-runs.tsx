"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";

import { ImportedAttempts } from "./imported-attempts";
import { FourRowScroll } from "@/components/four-row-scroll";
import { Button } from "@/components/ui/button";
import { CompletedRunsTable } from "@/app/(app)/benchmarks/completed-runs-table";
import {
  configurationTotalKey, fetchImportedAttempts, fetchTaskRunBatch, type ConfigurationTotal, type TaskRunBatchPage,
} from "@/data/runs-client";
import { familyTotals } from "@/data/run-family-totals";
import { createTaskRunPageLoader, type TaskRunPageLoader } from "@/data/task-run-page-loader";
import { ScoresStatus } from "@/components/scores-status";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroRunsByFamily } from "@/lib/zero-reads";

const GRADED_RUN_PAGE_SIZE = 20;

/** The page's task-expansion state: which tasks are open, the toggles, and each task's expansion row. */
export function useGradedRunExpansion(
  userId: string, gradedTaskIds: readonly string[], visibleTaskIds: readonly string[],
  active = true, includeHistory = false,
) {
  const [expansion, setExpansion] = useState<Set<string>>(() => new Set());
  const [pageLoader, setPageLoader] = useState(() => ({ userId, load: createTaskRunPageLoader() }));
  if (pageLoader.userId !== userId) {
    setPageLoader({ userId, load: createTaskRunPageLoader() });
  }
  const allExpanded =
    gradedTaskIds.length > 0 && gradedTaskIds.every((taskId) => expansion.has(taskId));

  /** Opens every graded task's runs in one step, or closes every visible expansion. */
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

  /** The expansion row for a task family (`org/name`), or null while it is collapsed. */
  function renderExpansion(taskId: string, family: string): ReactNode {
    if (!expansion.has(taskId)) return null;
    return (
      <TaskRunExpansion
        key={`${userId}:${taskId}`}
        taskId={taskId}
        family={family}
        devUserId={userId}
        active={active}
        loadPage={pageLoader.load}
        includeHistory={includeHistory}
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
  includeHistory = false,
}: {
  includeHistory?: boolean;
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
      <>
        <span className="text-faint" aria-label="0 graded trials">0</span>
        {includeHistory && (
          <button type="button" className="ml-2 text-accent hover:underline" aria-expanded={false} onClick={onToggle}>
            History
          </button>
        )}
      </>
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

/** One task family's graded runs: Zero's whole history, or REST's pages where no replica answers. */
export function TaskRunExpansion({
  taskId,
  family,
  devUserId,
  loadPage,
  includeHistory = false,
  active = true,
}: {
  taskId: string;
  family: string;
  devUserId: string;
  includeHistory?: boolean;
  loadPage?: TaskRunPageLoader;
  active?: boolean;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const [loadAllRounds, setLoadAllRounds] = useState(false);
  const warned = useRef<string | undefined>(undefined);
  const sentinel = useRef<HTMLDivElement>(null);
  const scrollKey = ["runs", "task-scroll", devUserId, taskId];
  const historyKey = ["runs", "imported", devUserId, taskId];
  const history = useQuery({
    queryKey: historyKey,
    enabled: active && includeHistory,
    queryFn: ({ signal }) => fetchImportedAttempts(taskId, signal),
  });
  useLiveSubjects(active && includeHistory ? [liveSubject.userRuns(devUserId), liveSubject.scores] : [], historyKey);
  const replica = useZeroRunsByFamily(family, active);
  // A row this bundle cannot parse leaves the family to REST, as the Runs list's window does.
  const folded = useMemo(() => {
    if (!Array.isArray(replica)) return undefined;
    try {
      return familyTotals(replica);
    } catch {
      return null;
    }
  }, [replica]);
  // A family this bundle cannot fold is logged once per family, outside render.
  useEffect(() => {
    if (folded === null && warned.current !== family) {
      console.warn("A task family's rows could not be folded; reading REST.", family);
      warned.current = family;
    }
  }, [folded, family]);
  const reading = replica === undefined || folded === null;
  const runs = useInfiniteQuery({
    queryKey: scrollKey,
    initialPageParam: 0,
    /** Fetch the family's graded runs by offset while no replica answers. */
    queryFn: async ({ pageParam, signal }): Promise<TaskRunBatchPage | null> => {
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
    enabled: active && reading,
  });
  // A REST-fed expansion re-reads as the viewer's runs finish or go, and while scores are stored;
  // Zero's rows arrive live and the family's whole history is already held.
  const storing = runs.data?.pages.some((page) => page?.scoresUpdating) ?? false;
  useLiveSubjects(reading ? [active && liveSubject.userRuns(devUserId), active && storing && liveSubject.scores] : [], scrollKey);
  const { refetch, fetchNextPage, hasNextPage, isFetching, isError } = runs;

  useEffect(() => {
    if (!active || !reading || !viewport.current || !sentinel.current || !hasNextPage || isFetching || isError) return;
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
  }, [active, reading, fetchNextPage, hasNextPage, isFetching, isError]);

  /** Drain older history serially after a trial disclosure opens, stopping on an error. */
  useEffect(() => {
    if (active && reading && loadAllRounds && hasNextPage && !isFetching && !isError) {
      void fetchNextPage({ cancelRefetch: false });
    }
  }, [active, reading, loadAllRounds, hasNextPage, isFetching, isError, fetchNextPage]);

  if (replica === ZERO_PENDING && !folded) return <p className="text-faint">loading…</p>;
  // A revoked grant is final for the page: sibling reads show unavailable rather than read REST for it.
  if (replica && !Array.isArray(replica) && replica !== ZERO_PENDING) {
    return <p className="text-faint">Graded runs unavailable.</p>;
  }
  const pages = runs.data?.pages;
  const error = reading ? runs.error : null;
  if (error && !pages) return <p role="alert" className="text-err">{error.message}</p>;
  if (reading && pages?.[0] === null) {
    return <p className="text-faint">Graded runs unavailable.</p>;
  }
  if (reading && !pages) return <p className="text-faint">loading…</p>;
  // Only a REST-fed expansion reads its pages; a replica's answer replaces them, flags included.
  const loaded = reading ? (pages ?? []).filter((page): page is TaskRunBatchPage => page !== null) : [];
  // An offset continuation can repeat a job a new run shifted across pages; the table takes each job once.
  const restRuns = [...new Map(loaded.flatMap((page) => page.items).map((run) => [run.jobId, run])).values()];
  const imported = includeHistory ? history.data ?? [] : [];
  const ids = new Set(imported.map((row) => row.job_id));
  const items = (folded ? folded.runs : restRuns).filter((item) => !ids.has(item.jobId));
  // Every REST page totals the same runs; a later page only adds configurations.
  const totals = folded?.totals ?? new Map<string, ConfigurationTotal>(loaded.flatMap((page) => page.configurations
    .map((total) => [configurationTotalKey(total.taskId, total.configurationDigest), total] as const)));
  const gradeCounts = folded?.gradeCounts ?? Object.assign({}, ...loaded.map((page) => page.gradeCounts)) as Record<string, number>;
  const updating = loaded.some((page) => page.scoresUpdating);
  const stale = loaded.some((page) => page.scoresStale);

  return (
    <section className="grid gap-3 font-mono text-[11.5px]" aria-busy={reading && isFetching}>
      <h3 className="section-label">graded runs</h3>
      <ScoresStatus updating={updating} stale={stale} />
      {includeHistory && history.isError && <p role="alert" className="text-err">Could not load imported attempts.</p>}
      <ImportedAttempts items={imported} />
      <FourRowScroll
        viewportRef={viewport}
        label={`Graded runs for task ${taskId}`}
        onScroll={(event) => {
          const element = event.currentTarget;
          if (element.scrollHeight - element.scrollTop - element.clientHeight <= 100
            && active && reading && hasNextPage && !isFetching && !isError) void fetchNextPage({ cancelRefetch: false });
        }}
      >
        {items.length === 0 ? (
          imported.length || (includeHistory && !history.isSuccess) ? null : <p className="text-faint">No graded runs.</p>
        ) : (
          <CompletedRunsTable runs={items} ariaLabel="Graded runs" showVersion scrollContained groupRounds active={active}
            totals={totals} gradeCounts={gradeCounts} onShowAllRounds={() => setLoadAllRounds(true)} />
        )}
        <div ref={sentinel} aria-hidden="true" className="h-px" />
        {reading && runs.isFetchingNextPage && <p role="status" className="text-faint">Loading older runs…</p>}
        {error && (
          <div role="alert" className="text-err">
            <span>{error.message}</span>
            <Button size="sm" disabled={isFetching} onClick={() => {
              void (runs.isFetchNextPageError ? fetchNextPage({ cancelRefetch: false }) : refetch());
            }}>Retry</Button>
          </div>
        )}
      </FourRowScroll>
    </section>
  );
}
