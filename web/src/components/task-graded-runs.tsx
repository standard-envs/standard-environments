"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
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
import { useScoreReadEnabled } from "@/lib/zero-leaderboard-page";
import { useZeroRunsByFamily } from "@/lib/zero-reads";

const GRADED_RUN_PAGE_SIZE = 20;
const EXPANSION_ROOT_MARGIN = "200px 0px";

/** The page's task-expansion state: which tasks are open, the toggles, and each task's expansion row. */
export function useGradedRunExpansion(
  userId: string, gradedTaskIds: readonly string[], visibleTaskIds: readonly string[],
  active = true, includeHistory = false,
) {
  const [expansion, setExpansion] = useState<Map<string, "manual" | "bulk">>(() => new Map());
  const [pageLoader, setPageLoader] = useState(() => ({ userId, load: createTaskRunPageLoader() }));
  if (pageLoader.userId !== userId) {
    setPageLoader({ userId, load: createTaskRunPageLoader() });
  }
  const allExpanded =
    gradedTaskIds.length > 0 && gradedTaskIds.every((taskId) => expansion.has(taskId));

  /** Opens every graded task's runs on demand, or closes every visible expansion. */
  function toggleAll() {
    setExpansion((current) => {
      const next = new Map(current);
      for (const taskId of allExpanded ? visibleTaskIds : gradedTaskIds) {
        if (allExpanded) next.delete(taskId);
        else if (!next.has(taskId)) next.set(taskId, "bulk");
      }
      return next;
    });
  }

  /** Opens or closes one task's graded runs immediately. */
  function toggleTask(taskId: string) {
    setExpansion((current) => {
      const next = new Map(current);
      if (next.has(taskId)) next.delete(taskId);
      else next.set(taskId, "manual");
      return next;
    });
  }

  /** The expansion row for a task family (`org/name`), or null while it is collapsed. */
  function renderExpansion(taskId: string, family: string): ReactNode {
    const mode = expansion.get(taskId);
    if (!mode) return null;
    return (
      <TaskRunExpansion
        key={`${userId}:${taskId}`}
        taskId={taskId}
        family={family}
        devUserId={userId}
        active={active}
        loadPage={pageLoader.load}
        includeHistory={includeHistory}
        defer={mode === "bulk"}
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

/** One task family's graded runs: deferred until near the viewport or focused when *defer* is set. */
export function TaskRunExpansion({
  taskId,
  family,
  devUserId,
  loadPage,
  includeHistory = false,
  active = true,
  defer = false,
}: {
  taskId: string;
  family: string;
  devUserId: string;
  includeHistory?: boolean;
  loadPage?: TaskRunPageLoader;
  active?: boolean;
  defer?: boolean;
}) {
  // Without IntersectionObserver nothing can report viewport proximity, so expansions load immediately.
  const [activatedBy, setActivatedBy] = useState<"none" | "visible" | "focus">(
    () => (!defer || typeof IntersectionObserver === "undefined" ? "visible" : "none"),
  );
  const containerRef = useRef<HTMLElement>(null);
  const ready = !defer || activatedBy !== "none";

  useEffect(() => {
    if (!active || ready || !containerRef.current || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        setActivatedBy((current) => (current === "none" ? "visible" : current));
      }
    }, { rootMargin: EXPANSION_ROOT_MARGIN });
    observer.observe(containerRef.current);
    return () => observer.disconnect();
  }, [active, ready]);

  if (!ready) {
    return (
      <section ref={containerRef} className="grid min-h-48 content-start gap-3 font-mono text-[11.5px]">
        <h3 className="section-label">graded runs</h3>
        <div
          role="region"
          aria-label={`Graded runs for task ${taskId}`}
          tabIndex={0}
          onFocus={() => setActivatedBy("focus")}
          className="min-h-40"
        />
      </section>
    );
  }

  return (
    <TaskRunExpansionBody
      taskId={taskId}
      family={family}
      devUserId={devUserId}
      loadPage={loadPage}
      includeHistory={includeHistory}
      active={active}
      deferred={defer}
      restoreFocus={activatedBy === "focus"}
    />
  );
}

/** Mounted expansion body: Zero's whole history, or REST's pages where no replica answers. */
function TaskRunExpansionBody({
  taskId,
  family,
  devUserId,
  loadPage,
  includeHistory,
  active,
  deferred,
  restoreFocus,
}: {
  taskId: string;
  family: string;
  devUserId: string;
  loadPage?: TaskRunPageLoader;
  includeHistory: boolean;
  active: boolean;
  deferred: boolean;
  restoreFocus: boolean;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const loadingTarget = useRef<HTMLDivElement>(null);
  const outcomeTarget = useRef<HTMLDivElement>(null);
  const pendingFocusRef = useRef(restoreFocus);
  const [loadAllRounds, setLoadAllRounds] = useState(false);
  const warned = useRef<string | undefined>(undefined);
  const sentinel = useRef<HTMLDivElement>(null);
  const scrollKey = ["runs", "task-scroll", devUserId, taskId];
  const historyKey = ["runs", "imported", devUserId, taskId];
  const historyEnabled = useScoreReadEnabled(historyKey, devUserId, active && includeHistory);
  const history = useQuery({
    queryKey: historyKey,
    enabled: historyEnabled,
    queryFn: ({ signal }) => fetchImportedAttempts(taskId, signal),
  });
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

  const revoked = Boolean(replica && !Array.isArray(replica) && replica !== ZERO_PENDING);
  const pages = runs.data?.pages;
  const error = reading ? runs.error : null;
  const isLoading = (replica === ZERO_PENDING && !folded) || (reading && !pages && !error);
  const isTerminal = revoked || Boolean(error && !pages) || (reading && pages?.[0] === null);
  const phase = isLoading ? "loading" : isTerminal ? "terminal" : "loaded";

  // Carry keyboard focus from the deferred shell through delayed loading without stealing it if moved.
  useLayoutEffect(() => {
    if (!pendingFocusRef.current) return;
    const current = document.activeElement;
    if (phase === "loading") {
      if (loadingTarget.current && (!current || current === document.body || current === loadingTarget.current)) {
        loadingTarget.current.focus({ preventScroll: true });
      } else {
        pendingFocusRef.current = false;
      }
      return;
    }
    const target = phase === "loaded" ? viewport.current : outcomeTarget.current;
    const stayed = !current || current === document.body || current === loadingTarget.current || Boolean(target?.contains(current));
    pendingFocusRef.current = false;
    if (stayed && target) target.focus({ preventScroll: true });
  }, [phase]);

  useEffect(() => {
    if (phase !== "loading" || !pendingFocusRef.current) return;
    /** Cancel focus restoration if the user moves focus outside this loading expansion. */
    const onFocusIn = (event: FocusEvent) => {
      if (event.target instanceof Node && !loadingTarget.current?.contains(event.target)) {
        pendingFocusRef.current = false;
      }
    };
    document.addEventListener("focusin", onFocusIn);
    return () => document.removeEventListener("focusin", onFocusIn);
  }, [phase]);

  /** Wrap deferred/focus-restored loading copy so height and keyboard position survive until rows mount. */
  const renderLoading = () => (deferred || restoreFocus
    ? <div ref={restoreFocus ? loadingTarget : undefined} tabIndex={restoreFocus ? -1 : undefined} className={deferred ? "min-h-48" : undefined}><p className="text-faint">loading…</p></div>
    : <p className="text-faint">loading…</p>);

  /** Wrap terminal status messages in a focus target only when carrying keyboard focus from a deferred shell. */
  const renderOutcome = (content: ReactNode) => (restoreFocus
    ? <div ref={outcomeTarget} tabIndex={-1}>{content}</div>
    : content);

  if (replica === ZERO_PENDING && !folded) return renderLoading();
  // A revoked grant is final for the page: sibling reads show unavailable rather than read REST for it.
  if (revoked) return renderOutcome(<p className="text-faint">Graded runs unavailable.</p>);
  if (error && !pages) return renderOutcome(<p role="alert" className="text-err">{error.message}</p>);
  if (reading && pages?.[0] === null) return renderOutcome(<p className="text-faint">Graded runs unavailable.</p>);
  if (reading && !pages) return renderLoading();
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
