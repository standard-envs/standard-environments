"use client";

import Link from "next/link";
import { Fragment, useEffect, useRef, useState } from "react";

import { ForkDialog, type ForkCandidate } from "@/components/fork-dialog";
import {
  capabilityColumn,
  domainColumn,
  isSelectable,
  TaskRowActions,
  TaskSetTable,
  type TaskSetColumn,
} from "@/components/task-set-table";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  DERIVED_CORPUS_ID,
  fetchPublicationTaskPage,
  knownLicense,
  qualifiedTaskName,
  type CorpusTask,
  type DatasetSummary,
} from "@/data/dataset-client";
import {
  useBenchmarkTaxonomyFacets,
  useBenchmarkTaskNames,
  useCorpusTasks,
  useDataset,
  GRADED_RESULTS_POLL_INTERVAL_MS,
} from "@/data/hooks";
import { datasetSource } from "@/data/run-groups-client";
import { useRuns, useTaskRunBatch } from "@/data/runs-hooks";
import type { TaskRunBatchPage } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { type BenchmarkView as View, useUrlView } from "@/lib/url-view";
import { heldLaunch, type HeldLaunch } from "@/lib/held-launch";
import { cn } from "@/lib/utils";

import { CompletedRunsTable } from "../completed-runs-table";

import { BenchmarkRuns } from "../../runs/benchmark-runs";
import {
  BenchmarkRunLauncher,
  MAX_SUBSET_TASKS,
} from "../../runs/benchmark-run-launcher";

/* Match the server's 500-row cap so the selector never promises a larger window. */
const PAGE_SIZES = [50, 100, 200, 500] as const;

/** Avoid duplicating the org prefix already present in qualified wire names. */
function qualifiedSlug(dataset: DatasetSummary): string {
  return dataset.name.includes("/") ? dataset.name : `${dataset.org}/${dataset.name}`;
}


const EMPTY_RUN_COUNTS: ReadonlyMap<string, number> = new Map();
const EMPTY_TASK_IDS: ReadonlySet<string> = new Set();
/* The server's page cap, so a whole-benchmark fork pages its ids in few calls. */
const FORK_RESOLVE_PAGE_SIZE = 500;

/** Every distinct task of one publication, in table order, for a whole-benchmark fork.
 * Membership is keyed by ordinal, so a task held twice is forked once, at its first place. */
async function allBenchmarkTasks(
  datasetId: string,
  signal: AbortSignal,
): Promise<readonly CorpusTask[]> {
  const tasks = new Map<string, CorpusTask>();
  let read = 0;
  for (;;) {
    const page = await fetchPublicationTaskPage(
      datasetId,
      { limit: FORK_RESOLVE_PAGE_SIZE, offset: read },
      signal,
    );
    read += page.items.length;
    for (const task of page.items) if (!tasks.has(task.id)) tasks.set(task.id, task);
    if (page.items.length === 0 || read >= page.total) return [...tasks.values()];
  }
}

/** One benchmark with server-filtered tasks and taxonomy, plus retained runs.
 * Initial query state arrives through the server component. */
export function BenchmarkDetail({
  datasetId,
  initialDomain = "",
  initialCategory = "",
  initialView = "tasks",
  initialGroupId,
}: {
  datasetId: string;
  initialDomain?: string;
  initialCategory?: string;
  initialView?: View;
  initialGroupId?: string;
}) {
  return (
    <BenchmarkDetailForDataset
      key={datasetId}
      datasetId={datasetId}
      initialDomain={initialDomain}
      initialCategory={initialCategory}
      initialView={initialView}
      initialGroupId={initialGroupId}
    />
  );
}

/** Filter benchmark tasks while retaining selection and launch configuration. */
function BenchmarkDetailForDataset({
  datasetId,
  initialDomain = "",
  initialCategory = "",
  initialView = "tasks",
  initialGroupId,
}: {
  datasetId: string;
  initialDomain?: string;
  initialCategory?: string;
  initialView?: View;
  initialGroupId?: string;
}) {
  const { identity, capabilities } = useIdentity();
  const [view, selectView] = useUrlView(initialView);
  const [forking, setForking] = useState<{
    count: number;
    resolve: (signal: AbortSignal) => Promise<readonly ForkCandidate[]>;
  } | null>(null);
  /* Rows seen on any page, so a subset picked across pages resolves to names. */
  const seenTasks = useRef(new Map<string, CorpusTask>());
  const [search, setSearch] = useState("");
  const [showMetadata, setShowMetadata] = useState(false);
  const [domain, setDomain] = useState(initialDomain);

  const [category, setCategory] = useState(initialCategory);
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);
  const [selectionState, setSelectionState] = useState(() => ({
    userId: identity.userId,
    selectedTaskIds: new Set<string>(),
    wholeBenchmarkSelected: false,
  }));
  /* Run expansion stays independent from task selection. */
  const [runExpansion, setRunExpansion] = useState<
    Map<string, "individual" | "batch">
  >(
    () => new Map(),
  );

  /** Return to page one so a narrower filter cannot strand the offset. */
  function filter(next: { search?: string; domain?: string; category?: string }) {
    if (next.search !== undefined) setSearch(next.search);
    if (next.domain !== undefined) setDomain(next.domain);
    if (next.category !== undefined) setCategory(next.category);
    setOffset(0);
  }

  const source = datasetSource(datasetId);
  const dataset = useDataset(datasetId, identity.userId);
  const domains = useBenchmarkTaxonomyFacets(datasetId, "domain", identity.userId);
  const categories = useBenchmarkTaxonomyFacets(
    datasetId,
    "category",
    identity.userId,
  );
  const tasks = useCorpusTasks(identity.userId, {
    ...(search ? { q: search } : {}),
    ...(domain ? { domain } : {}),
    ...(category ? { category } : {}),
    ...(datasetId !== DERIVED_CORPUS_ID ? { datasetId } : {}),
    offset,
    limit: pageSize,
  });
  const hasDomains = (domains.data?.items.length ?? 0) > 0;
  const hasCategories = (categories.data?.items.length ?? 0) > 0;

  /** Full membership feeds per-task run counts; the Runs tab uses the server join. */
  const scoped = datasetId !== DERIVED_CORPUS_ID;
  const membership = useBenchmarkTaskNames(datasetId, identity.userId, scoped, {
    refetchInterval: view === "tasks" ? GRADED_RESULTS_POLL_INTERVAL_MS : false,
  });

  const page = tasks.data;
  // Blocked ids across every page visited; the latest read of a page replaces what it said before.
  const [blockedSeen, setBlockedSeen] = useState<ReadonlySet<string>>(new Set());
  const [blockedFrom, setBlockedFrom] = useState<{
    page: typeof page;
    placeholder: boolean;
    datasetId: string;
    userId: string;
  }>({ page: undefined, placeholder: false, datasetId, userId: identity.userId });
  const sameScope = datasetId === blockedFrom.datasetId && identity.userId === blockedFrom.userId;
  if (page !== blockedFrom.page || tasks.isPlaceholderData !== blockedFrom.placeholder || !sameScope) {
    setBlockedFrom({ page, placeholder: tasks.isPlaceholderData, datasetId, userId: identity.userId });
    const next = new Set(sameScope ? blockedSeen : []);
    // A placeholder is the previous query's page, possibly another identity's: it says nothing new.
    for (const task of tasks.isPlaceholderData ? [] : (page?.items ?? [])) {
      if (isSelectable(task)) next.delete(task.id);
      else next.add(task.id);
    }
    // An all-mode selection cannot name which tasks to leave out, so a newly known blocked task ends it.
    if (next.size > 0) {
      setSelectionState((current) =>
        current.wholeBenchmarkSelected
          ? { ...current, selectedTaskIds: new Set<string>(), wholeBenchmarkSelected: false }
          : current,
      );
    }
    if (next.size !== blockedSeen.size || [...next].some((id) => !blockedSeen.has(id))) setBlockedSeen(next);
  }
  useEffect(() => {
    for (const task of page?.items ?? []) seenTasks.current.set(task.id, task);
  }, [page]);

  const runCounts = membership.data?.runCounts ?? EMPTY_RUN_COUNTS;
  const shown = page ? page.items.length : 0;
  const window = page && shown > 0 ? `${page.offset + 1}–${page.offset + shown}` : "0";
  const totalTaskCount =
    dataset.data?.taskCount ?? domains.data?.total ?? page?.total ?? 0;
  const activeSelection =
    selectionState.userId === identity.userId
      ? selectionState
      : {
          userId: identity.userId,
          selectedTaskIds: EMPTY_TASK_IDS,
          wholeBenchmarkSelected: false,
        };
  const { selectedTaskIds, wholeBenchmarkSelected } = activeSelection;
  const selectedTaskCount = wholeBenchmarkSelected
    ? totalTaskCount
    : selectedTaskIds.size;
  /* The header checkbox can only ever emit a subset of rendered IDs (ticket
     172); "Select entire benchmark" is the one control allowed to emit "all". */
  // A picked task that became unrunnable stays ticked so it can be unticked, but never reaches the launch.
  const launchTaskIds = [...selectedTaskIds].filter((id) => !blockedSeen.has(id));
  const launchTaskCount = wholeBenchmarkSelected ? totalTaskCount : launchTaskIds.length;
  const taskSelection = wholeBenchmarkSelected
    ? ({ mode: "all" } as const)
    : ({ mode: "subset", taskIds: launchTaskIds } as const);
  // Mounted from the first selection on, so unselecting every task keeps its picks.
  const launcherKey = `${datasetId}:${identity.userId}`;
  const [launcherOpenedFor, setLauncherOpenedFor] = useState<string | null>(null);
  const [launching, setLaunching] = useState(false);
  const [held, setHeld] = useState<HeldLaunch | null>(null);
  const liveKey = JSON.stringify(taskSelection);
  const picksKey = JSON.stringify([wholeBenchmarkSelected, ...selectedTaskIds]);
  const nextHeld = heldLaunch(held, liveKey, picksKey, launching);
  if (nextHeld !== held) setHeld(nextHeld);
  if (selectedTaskCount > 0 && launcherOpenedFor !== launcherKey) {
    setLauncherOpenedFor(launcherKey);
  }

  const rows = page?.items.map((task) => ({ task })) ?? [];
  // A whole-benchmark launch would include a task known to be blocked, so the control is withheld.
  const pageHasBlockedTask = blockedSeen.size > 0;
  const pageTaskIds = rows.filter(({ task }) => isSelectable(task)).map(({ task }) => task.id);
  const pageGradedTaskIds = page?.items
    .filter((task) => {
      const count = runCounts.get(qualifiedTaskName(task));
      return count === undefined ? membership.data?.truncated === true : count > 0;
    })
    .map((task) => task.id) ?? [];
  const allPageRunsExpanded =
    pageGradedTaskIds.length > 0 &&
    pageGradedTaskIds.every((taskId) => runExpansion.has(taskId));
  const pageBatchTaskIds = pageGradedTaskIds.filter(
    (taskId) => runExpansion.get(taskId) === "batch",
  );
  const batchRuns = useTaskRunBatch(
    identity.userId,
    pageBatchTaskIds,
    BATCH_GRADED_RUN_PAGE_SIZE,
    { refetchInterval: GRADED_RESULTS_POLL_INTERVAL_MS },
  );

  function toggleAllPageRuns() {
    setRunExpansion((current) => {
      const next = new Map(current);
      for (const taskId of pageGradedTaskIds) {
        if (allPageRunsExpanded) next.delete(taskId);
        else next.set(taskId, "batch");
      }
      return next;
    });
  }

  function toggleTaskRuns(taskId: string) {
    setRunExpansion((current) => {
      const next = new Map(current);
      if (next.has(taskId)) next.delete(taskId);
      else next.set(taskId, "individual");
      return next;
    });
  }
  const pageUnselectedIds = pageTaskIds.filter((id) => !selectedTaskIds.has(id));
  const pageSelectedCount = pageTaskIds.length - pageUnselectedIds.length;
  const pageFullySelected =
    pageTaskIds.length > 0 && pageUnselectedIds.length === 0;
  const remainingCapacity = MAX_SUBSET_TASKS - launchTaskIds.length;
  /* Only an empty page blocks the header outright — removing an already
     partially selected page never exceeds the cap (PR 232 review). */
  const pageCannotFitSelection =
    pageSelectedCount === 0 && pageUnselectedIds.length > remainingCapacity;
  const pageAllSelected = wholeBenchmarkSelected || pageFullySelected;
  const pageSomeSelected =
    !wholeBenchmarkSelected && pageSelectedCount > 0 && !pageAllSelected;
  const onPageIds = new Set(rows.map(({ task }) => task.id));
  const selectedOffPageCount = wholeBenchmarkSelected
    ? 0
    : [...selectedTaskIds].filter((id) => !onPageIds.has(id)).length;
  const headerDisabled =
    wholeBenchmarkSelected || pageTaskIds.length === 0 || pageCannotFitSelection;
  const headerTitle = pageCannotFitSelection
    ? `Selecting this page would exceed the ${MAX_SUBSET_TASKS}-task subset limit.`
    : undefined;

  function toggleTaskSelection(taskId: string) {
    setSelectionState((current) => {
      if (current.userId === identity.userId && current.wholeBenchmarkSelected) {
        return current;
      }
      const currentTaskIds =
        current.userId === identity.userId
          ? current.selectedTaskIds
          : EMPTY_TASK_IDS;
      const next = new Set(currentTaskIds);
      if (next.has(taskId)) next.delete(taskId);
      else if (launchableCount(next) < MAX_SUBSET_TASKS) next.add(taskId);
      return {
        userId: identity.userId,
        selectedTaskIds: next,
        wholeBenchmarkSelected: false,
      };
    });
  }

  /** How many of these picks can launch: a pick known to be blocked keeps its tick but no slot. */
  function launchableCount(ids: ReadonlySet<string>) {
    return [...ids].filter((id) => !blockedSeen.has(id)).length;
  }

  /** Adds all unselected page IDs, or none; removes the page's selected
   * IDs instead when the rest can't fit — removal never exceeds the cap. */
  function toggleCurrentPageSelection() {
    setSelectionState((current) => {
      const currentWhole =
        current.userId === identity.userId && current.wholeBenchmarkSelected;
      if (currentWhole) return current;
      const ids = pageTaskIds;
      if (ids.length === 0) return current;
      const currentTaskIds =
        current.userId === identity.userId
          ? current.selectedTaskIds
          : EMPTY_TASK_IDS;
      const next = new Set(currentTaskIds);
      const unselected = ids.filter((id) => !next.has(id));
      const selected = ids.filter((id) => next.has(id));
      if (unselected.length === 0 || unselected.length > MAX_SUBSET_TASKS - launchableCount(next)) {
        if (selected.length === 0) return current;
        for (const id of selected) next.delete(id);
      } else {
        for (const id of unselected) next.add(id);
      }
      return {
        userId: identity.userId,
        selectedTaskIds: next,
        wholeBenchmarkSelected: false,
      };
    });
  }

  /** The one control allowed to emit `{ mode: "all" }` — separate from, and
   * never sharing semantics with, the page-scoped header checkbox. */
  function selectWholeBenchmark() {
    setSelectionState({
      userId: identity.userId,
      selectedTaskIds: new Set(),
      wholeBenchmarkSelected: true,
    });
  }

  /** Opens the fork dialog on the selection, resolving the whole benchmark's ids only when needed. */
  // Reviewed (2026-09-30): a whole benchmark forks with no total cap by the
  // principal's choice (catalog benchmarks reach 12k tasks); the server bounds
  // each request at 50 ids, and the dialog sends them 25 at a time.
  function forkSelection() {
    const ids = [...selectedTaskIds];
    setForking({
      count: selectedTaskCount,
      resolve: wholeBenchmarkSelected
        ? (signal: AbortSignal) => allBenchmarkTasks(datasetId, signal)
        : async () =>
            ids.map(
              (id) =>
                seenTasks.current.get(id) ?? {
                  id,
                  org: "",
                  name: id,
                  title: id,
                },
            ),
    });
  }

  function clearSelection() {
    setSelectionState({
      userId: identity.userId,
      selectedTaskIds: new Set(),
      wholeBenchmarkSelected: false,
    });
  }

  const license = knownLicense(dataset.data?.provenance.licenseExpression ?? null);

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow={
          <Link href="/benchmarks" className="hover:text-text">
            benchmark / detail
          </Link>
        }
        title={dataset.data ? qualifiedSlug(dataset.data) : datasetId}
        description={dataset.data?.description ?? "Task inventory, sector coverage, and execution history."}
        meta={
          <>
            {dataset.data?.version ? <Chip>v{dataset.data.version}</Chip> : null}
            {license ? <Chip title="licence">{license}</Chip> : null}
            {datasetId === DERIVED_CORPUS_ID ? <Chip tone="warn">derived</Chip> : null}
          </>
        }
        actions={
          view === "tasks" ? (
            <>
              <span className="font-mono text-[11px] text-faint">
                {page ? `${window} of ${page.total}` : "—"}
              </span>
              <label className="hidden items-center gap-1.5 font-mono text-[11px] text-faint sm:flex">
                per page
                <select
                  className="input"
                  value={pageSize}
                  onChange={(event) => {
                    setPageSize(Number(event.target.value));
                    setOffset(0);
                  }}
                >
                  {PAGE_SIZES.map((size) => (
                    <option key={size} value={size}>
                      {size}
                    </option>
                  ))}
                </select>
              </label>
            </>
          ) : undefined
        }
      />

      {/* Tasks and live Runs are two views of the same benchmark. */}
      <div
        role="tablist"
        aria-label="Benchmark views"
        className="flex items-center gap-1 border-b border-border-soft bg-panel/55 px-4 py-2 backdrop-blur"
      >
        {(
          [
            ["tasks", "Tasks"],
            ["runs", "Runs"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={view === id}
            onClick={() => selectView(id)}
            className={cn(
              "rounded px-2 py-1 font-mono text-[11.5px]",
              view === id
                ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_25%,transparent)]"
                : "text-faint hover:bg-elev hover:text-muted",
            )}
          >
            {label}
          </button>
        ))}
      </div>

      {view === "runs" ? (
        <BenchmarkRuns key={initialGroupId ?? ""} source={source} initialGroupId={initialGroupId} />
      ) : null}
      {/* Tasks stays mounted under Runs: its launcher may hold a launch in flight. */}
      <div hidden={view !== "tasks"}>
      {/* Report incomplete membership instead of presenting unknown counts as empty. */}
      {membership.error ? (
        <p role="alert" className="px-3.5 pt-2 font-mono text-[11.5px] text-err">
          {membership.error.message}
        </p>
      ) : membership.data?.truncated ? (
        <p className="px-3.5 pt-2 font-mono text-[11px] text-faint">
          Membership walk hit its page cap; per-task run counts may be
          incomplete.
        </p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft px-3.5 py-2">
        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Search
          <input
            className="rounded border border-border bg-elev px-2 py-1 text-[12px] text-text"
            value={search}
            placeholder="title or name"
            onChange={(event) => filter({ search: event.target.value })}
          />
        </label>
        {hasDomains ? (
          <div role="group" aria-label="Domains">
            <label className="grid gap-1 text-xs text-muted">
              Domain
              <select className="input max-w-64" value={domain} onChange={(event) => filter({ domain: event.target.value })}>
                <option value="">All domains · {domains.data?.total ?? "—"}</option>
                {domains.data?.items.map((item) => (
                  <option key={item.value} value={item.value}>{item.value} · {item.taskCount}</option>
                ))}
              </select>
            </label>
          </div>
        ) : null}
        {hasCategories ? (
          <div role="group" aria-label="Capabilities">
            <label className="grid gap-1 text-xs text-muted">
              Capability
              <select className="input max-w-64" value={category} onChange={(event) => filter({ category: event.target.value })}>
                <option value="">All capabilities · {categories.data?.total ?? "—"}</option>
                {categories.data?.items.map((item) => (
                  <option key={item.value} value={item.value}>{item.value} · {item.taskCount}</option>
                ))}
              </select>
            </label>
          </div>
        ) : null}
        <label className="ml-auto flex items-center gap-2 text-xs text-muted">
          <input type="checkbox" checked={showMetadata} onChange={(event) => setShowMetadata(event.target.checked)} />
          Show task metadata
        </label>
      </div>

      {datasetId !== DERIVED_CORPUS_ID ? (
        <fieldset disabled={launching} className="contents">
          <div className="flex flex-wrap items-center gap-3 border-b border-border-soft px-3.5 py-2 font-mono text-[11px] text-faint">
            {wholeBenchmarkSelected ? (
              <span>All {totalTaskCount} tasks selected.</span>
            ) : selectedOffPageCount > 0 ? (
              <span>
                {selectedOffPageCount} selected task
                {selectedOffPageCount === 1 ? "" : "s"} outside this page.
              </span>
            ) : null}
            {/* Reviewed: Fork is gated by write capability alone, on purpose. CLAUDE.md
                no longer asks for new controls to ship hidden (PR 582 dropped the clause). */}
            {selectedTaskCount > 0 && capabilities.canWrite ? (
              <Button size="sm" onClick={forkSelection}>
                Fork selected ({selectedTaskCount})
              </Button>
            ) : null}
            {selectedTaskCount > 0 ? (
              <Button size="sm" variant="ghost" onClick={clearSelection}>
                Clear selection
              </Button>
            ) : null}
            {!wholeBenchmarkSelected && totalTaskCount > 0 && !pageHasBlockedTask ? (
              <Button size="sm" variant="ghost" onClick={selectWholeBenchmark}>
                Select entire benchmark ({totalTaskCount} tasks)
              </Button>
            ) : null}
            {selectedTaskCount === 0 && pageGradedTaskIds.length > 0 ? (
              <Button size="sm" variant="ghost" onClick={toggleAllPageRuns}>
                {allPageRunsExpanded ? "Hide all graded runs" : "Show all graded runs"}
              </Button>
            ) : null}
          </div>
        </fieldset>
      ) : null}

      {launcherOpenedFor === launcherKey && datasetId !== DERIVED_CORPUS_ID ? (
        <div hidden={nextHeld === null && launchTaskCount === 0}>
          <BenchmarkRunLauncher
            source={source}
            devUserId={identity.userId}
            taskSelection={taskSelection}
            selectedTaskCount={launchTaskCount}
            resultKey={nextHeld?.key ?? liveKey}
            totalTaskCount={totalTaskCount}
            onLaunchingChange={setLaunching}
          />
        </div>
      ) : null}

      {selectedTaskCount > 0 && pageGradedTaskIds.length > 0 ? (
        <div
          role="group"
          aria-label="Selected task run results"
          className="flex items-center justify-end border-b border-border-soft px-3.5 py-2"
        >
          <Button size="sm" variant="ghost" onClick={toggleAllPageRuns}>
            {allPageRunsExpanded ? "Hide all graded runs" : "Show all graded runs"}
          </Button>
        </div>
      ) : null}

      {!wholeBenchmarkSelected &&
      launchTaskCount >= MAX_SUBSET_TASKS &&
      launchTaskCount < totalTaskCount ? (
        <p className="border-b border-border-soft px-3.5 py-2 font-mono text-[11px] text-warn">
          The 500-task subset limit is reached. Remove one to choose another.
        </p>
      ) : null}

      {tasks.isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : tasks.error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
          {tasks.error.message}
        </p>
      ) : shown === 0 ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">
          No tasks match this filter.
        </p>
      ) : (
        <>
          {/* A launch captured this selection; nothing in the table moves until it lands. */}
          <fieldset disabled={launching} className="contents">
            <TaskSetTable
              rows={rows}
              taskHref={(task) => `/tasks/${task.id}/inspect`}
              selection={{
                isSelected: (id) => wholeBenchmarkSelected || selectedTaskIds.has(id),
                isDisabled: (id) =>
                  wholeBenchmarkSelected ||
                  (!selectedTaskIds.has(id) && launchTaskIds.length >= MAX_SUBSET_TASKS),
                onToggle: toggleTaskSelection,
                header: {
                  label: "Select all tasks on this page",
                  checked: pageAllSelected,
                  indeterminate: pageSomeSelected,
                  disabled: headerDisabled,
                  title: headerTitle,
                  onToggle: toggleCurrentPageSelection,
                },
              }}
              columns={[
                domainColumn(),
                capabilityColumn(),
                {
                  heading: "Graded runs",
                  cellClassName: "px-3.5 py-2.5 font-mono text-[11.5px]",
                  cell: ({ task }) => (
                    <GradedRunsToggle
                      count={runCounts.get(qualifiedTaskName(task))}
                      expanded={runExpansion.has(task.id)}
                      onToggle={() => toggleTaskRuns(task.id)}
                    />
                  ),
                },
                ...(showMetadata ? metadataColumns : []),
              ]}
              actions={({ task }) => (
                <TaskRowActions
                  task={task}
                  canWrite={capabilities.canWrite}
                  onFork={(forked) => setForking({ count: 1, resolve: async () => [forked] })}
                />
              )}
              expansion={({ task }) =>
                runExpansion.has(task.id) ? (
                  <TaskRunExpansion
                    key={`${identity.userId}:${runExpansion.get(task.id)}`}
                    taskId={task.id}
                    devUserId={identity.userId}
                    batchResult={pageBatchTaskIds.includes(task.id) ? {
                      page: batchRuns.data?.get(task.id),
                      unavailable: batchRuns.data === null,
                      error: batchRuns.error,
                      isFetching: batchRuns.isFetching,
                    } : undefined}
                  />
                ) : null
              }
            />
          </fieldset>

          <nav
            aria-label="Corpus pages"
            className="flex items-center justify-end gap-2 border-b border-border-soft px-3.5 py-2"
          >
            <Button
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - pageSize))}
            >
              Previous page
            </Button>
            <Button
              disabled={!page || page.offset + shown >= page.total}
              onClick={() => setOffset(offset + pageSize)}
            >
              Next page
            </Button>
          </nav>
        </>
      )}
      </div>

      {/* Publication provenance remains visible in both benchmark views. */}
      {dataset.data ? (
        <dl className="grid max-w-2xl grid-cols-[150px_1fr] gap-x-3 gap-y-1 p-3.5 font-mono text-[11.5px]">
          <dt className="text-faint">licence</dt>
          <dd className={license ? undefined : "text-faint"}>
            {license ?? "not recorded"}
          </dd>
          {license ? (
            <Fragment>
              <dt className="text-faint">licence source</dt>
              <dd>{dataset.data.provenance.licenseSource ?? "—"}</dd>
            </Fragment>
          ) : null}
          <dt className="text-faint">upstream</dt>
          <dd className="break-all">{dataset.data.provenance.sourceUpstream}</dd>
          <dt className="text-faint">source revision</dt>
          <dd className="break-all">
            {dataset.data.provenance.sourceRevisionKind}{" "}
            {dataset.data.provenance.sourceRevisionValue}
          </dd>
          <dt className="text-faint">converter</dt>
          <dd>
            {dataset.data.provenance.converterName}{" "}
            {dataset.data.provenance.converterVersion}
          </dd>
          <dt className="text-faint">harbor</dt>
          <dd>{dataset.data.provenance.harborVersion}</dd>
        </dl>
      ) : dataset.isPending ? null : (
        <UnavailablePanel endpoint={`GET /datasets/${datasetId}`}>
          The publication&apos;s provenance — licence, upstream, source revision,
          converter, and Harbor version — would appear here. Membership order,
          step counts, and per-task bundle paths live behind{" "}
          <code>GET /datasets/{"{id}"}/tasks</code> and are why this table lists
          the corpus by provenance rather than by dataset id.
        </UnavailablePanel>
      )}
      {forking ? (
        <ForkDialog
          devUserId={identity.userId}
          count={forking.count}
          resolveTasks={forking.resolve}
          onClose={() => setForking(null)}
        />
      ) : null}
    </div>
  );
}

const GRADED_RUN_PAGE_SIZE = 20;
const BATCH_GRADED_RUN_PAGE_SIZE = 5;

/** The Difficulty, Apps and Digest columns behind "Show task metadata". */
const metadataColumns: readonly TaskSetColumn<{ task: CorpusTask }>[] = [
  { heading: "Difficulty", cell: ({ task }) => task.difficulty ?? <span className="text-faint">—</span>, cellClassName: "px-3.5 py-2.5 font-mono text-[11.5px] text-muted" },
  {
    heading: "Apps",
    cellClassName: "px-3.5 py-2.5",
    cell: ({ task }) => (
      <span className="flex flex-wrap gap-1">
        {task.appSlugs.length === 0 ? (
          <span className="font-mono text-[11px] text-faint">—</span>
        ) : (
          task.appSlugs.map((slug) => <Chip key={slug}>{slug}</Chip>)
        )}
      </span>
    ),
  },
  {
    heading: "Digest",
    cellClassName: "px-3.5 py-2.5 font-mono text-[11px] text-faint",
    cellTitle: ({ task }) => task.digest,
    cell: ({ task }) => <>{task.digest.slice(0, 13)}…</>,
  },
];

/** A task's graded-run count as the toggle for its expansion; unknown counts show a dash. */
function GradedRunsToggle({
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

function TaskRunExpansion({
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
        <CompletedRunsTable runs={page.items} ariaLabel="Completed graded runs" />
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
