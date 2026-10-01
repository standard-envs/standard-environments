"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { Fragment, useEffect, useRef, useState } from "react";

import { ForkDialog, type ForkCandidate } from "@/components/fork-dialog";
import { StateChip } from "@/components/state-chip";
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
} from "@/data/hooks";
import { datasetSource } from "@/data/run-groups-client";
import { useRuns, useTaskRunBatch } from "@/data/runs-hooks";
import type { TaskRunBatchPage } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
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

type View = "tasks" | "runs";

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
      key={`${datasetId}:${initialView}:${initialGroupId ?? ""}`}
      datasetId={datasetId}
      initialDomain={initialDomain}
      initialCategory={initialCategory}
      initialView={initialView}
      initialGroupId={initialGroupId}
    />
  );
}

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
  const router = useRouter();
  const [view, setView] = useState<View>(initialView);
  const [forking, setForking] = useState<{
    count: number;
    resolve: (signal: AbortSignal) => Promise<readonly ForkCandidate[]>;
  } | null>(null);
  /* Rows seen on any page, so a subset picked across pages resolves to names. */
  const seenTasks = useRef(new Map<string, CorpusTask>());
  const [search, setSearch] = useState("");
  const [domain, setDomain] = useState(initialDomain);

  function selectView(nextView: View) {
    setView(nextView);
    const url = new URL(document.URL);
    if (nextView === "runs") {
      url.searchParams.set("view", "runs");
    } else {
      url.searchParams.delete("view");
      url.searchParams.delete("group");
    }
    router.replace(`${url.pathname}${url.search}`, { scroll: false });
  }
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
  const taskSelection = wholeBenchmarkSelected
    ? ({ mode: "all" } as const)
    : ({ mode: "subset", taskIds: [...selectedTaskIds] } as const);
  // Mounted from the first selection on, so unselecting every task keeps its picks.
  const launcherKey = `${datasetId}:${identity.userId}`;
  const [launcherOpenedFor, setLauncherOpenedFor] = useState<string | null>(null);
  const [launching, setLaunching] = useState(false);
  if (selectedTaskCount > 0 && launcherOpenedFor !== launcherKey) {
    setLauncherOpenedFor(launcherKey);
  }

  const pageTaskIds = page?.items.map((task) => task.id) ?? [];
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
  const remainingCapacity = MAX_SUBSET_TASKS - selectedTaskIds.size;
  /* Only an empty page blocks the header outright — removing an already
     partially selected page never exceeds the cap (PR 232 review). */
  const pageCannotFitSelection =
    pageSelectedCount === 0 && pageUnselectedIds.length > remainingCapacity;
  const pageAllSelected = wholeBenchmarkSelected || pageFullySelected;
  const pageSomeSelected =
    !wholeBenchmarkSelected && pageSelectedCount > 0 && !pageAllSelected;
  const selectedOffPageCount = wholeBenchmarkSelected
    ? 0
    : selectedTaskCount - pageSelectedCount;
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
      else if (next.size < MAX_SUBSET_TASKS) next.add(taskId);
      return {
        userId: identity.userId,
        selectedTaskIds: next,
        wholeBenchmarkSelected: false,
      };
    });
  }

  /** Adds all unselected page IDs, or none; removes the page's selected
   * IDs instead when the rest can't fit — removal never exceeds the cap. */
  function toggleCurrentPageSelection() {
    setSelectionState((current) => {
      const currentWhole =
        current.userId === identity.userId && current.wholeBenchmarkSelected;
      if (currentWhole) return current;
      const ids = page?.items.map((task) => task.id) ?? [];
      if (ids.length === 0) return current;
      const currentTaskIds =
        current.userId === identity.userId
          ? current.selectedTaskIds
          : EMPTY_TASK_IDS;
      const next = new Set(currentTaskIds);
      const unselected = ids.filter((id) => !next.has(id));
      const selected = ids.filter((id) => next.has(id));
      if (unselected.length === 0 || unselected.length > MAX_SUBSET_TASKS - next.size) {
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
        <BenchmarkRuns source={source} initialGroupId={initialGroupId} />
      ) : (
      <>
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
        <div className="flex-1" />
      </div>

      {/* Omit taxonomy controls when the benchmark has no values for them. */}
      {hasDomains ? (
        <div
          className="flex flex-wrap items-center gap-1.5 border-b border-border-soft px-3.5 py-2"
          role="group"
          aria-label="Domains"
        >
          <span className="section-label mr-1">Domain</span>
          <button type="button" onClick={() => filter({ domain: "" })}>
            <Chip tone={domain === "" ? "accent" : "neutral"}>
              all · {domains.data?.total ?? "—"}
            </Chip>
          </button>
          {domains.data?.items.map((item) => (
            <button
              key={item.value}
              type="button"
              aria-pressed={domain === item.value}
              onClick={() =>
                filter({ domain: domain === item.value ? "" : item.value })
              }
            >
              <Chip tone={domain === item.value ? "accent" : "neutral"}>
                {item.value} · {item.taskCount}
              </Chip>
            </button>
          ))}
        </div>
      ) : null}

      {hasCategories ? (
        <div
          className="flex flex-wrap items-center gap-1.5 border-b border-border-soft px-3.5 py-2"
          role="group"
          aria-label="Capabilities"
        >
          <span className="section-label mr-1">Capability</span>
          <button type="button" onClick={() => filter({ category: "" })}>
            <Chip tone={category === "" ? "accent" : "neutral"}>
              all · {categories.data?.total ?? "—"}
            </Chip>
          </button>
          {categories.data?.items.map((item) => (
            <button
              key={item.value}
              type="button"
              aria-pressed={category === item.value}
              onClick={() =>
                filter({ category: category === item.value ? "" : item.value })
              }
            >
              <Chip tone={category === item.value ? "accent" : "neutral"}>
                {item.value} · {item.taskCount}
              </Chip>
            </button>
          ))}
        </div>
      ) : null}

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
            {!wholeBenchmarkSelected && totalTaskCount > 0 ? (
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
        <div hidden={selectedTaskCount === 0}>
          <BenchmarkRunLauncher
            source={source}
            devUserId={identity.userId}
            taskSelection={taskSelection}
            selectedTaskCount={selectedTaskCount}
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
      selectedTaskCount >= MAX_SUBSET_TASKS &&
      selectedTaskCount < totalTaskCount ? (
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
            <table
              aria-label="Benchmark tasks"
              className="w-full border-collapse text-[12.5px]"
            >
              <thead>
                <tr className="border-b border-border-soft text-left">
                  {["Task", "Domain", "Capability", "Graded runs", "Difficulty", "Apps", "Digest", ""].map(
                    (heading, index) => (
                      <th
                        key={heading || `actions-${index}`}
                        className="section-label px-3.5 py-2 font-semibold"
                      >
                        {index === 0 ? (
                          <label className="flex items-center gap-2">
                            <input
                              ref={(input) => {
                                if (input) {
                                  input.indeterminate = pageSomeSelected;
                                }
                              }}
                              type="checkbox"
                              aria-label="Select all tasks on this page"
                              checked={pageAllSelected}
                              disabled={headerDisabled}
                              aria-disabled={headerDisabled}
                              title={headerTitle}
                              onChange={toggleCurrentPageSelection}
                            />
                            {heading}
                          </label>
                        ) : heading}
                      </th>
                    ),
                  )}
                </tr>
              </thead>
              <tbody>
                {page?.items.map((task) => (
                  <Fragment key={task.id}>
                  <tr className="border-b border-border-soft hover:bg-elev">
                    <td className="px-3.5 py-2.5">
                      <div className="flex items-start gap-2">
                        <input
                          type="checkbox"
                          className="mt-0.5"
                          aria-label={`Select ${task.title}`}
                          checked={
                            wholeBenchmarkSelected || selectedTaskIds.has(task.id)
                          }
                          disabled={
                            wholeBenchmarkSelected ||
                            (!selectedTaskIds.has(task.id) &&
                              selectedTaskIds.size >= MAX_SUBSET_TASKS)
                          }
                          onChange={() => toggleTaskSelection(task.id)}
                        />
                        <Link href={`/tasks/${task.id}/inspect`} className="block">
                          <span className="font-mono text-[12px] text-faint">
                            {task.org}/
                          </span>
                          <span className="font-mono text-[12.5px] font-medium">
                            {task.name}
                          </span>
                          <span className="ml-2 font-mono text-[10.5px] text-faint">
                            v{task.version}
                          </span>
                          <div className="mt-0.5 flex items-center gap-2 text-[12px] text-muted">
                            {task.title}
                            <StateChip
                              state={task.state}
                              provenance={task.provenance}
                            />
                          </div>
                        </Link>
                      </div>
                    </td>
                    <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                      {task.domain ?? <span className="text-faint">—</span>}
                    </td>
                    <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                      {task.category ?? <span className="text-faint">—</span>}
                    </td>
                    <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
                      {(() => {
                        const qualified = qualifiedTaskName(task);
                        const count = runCounts.get(qualified);
                        const expanded = runExpansion.has(task.id);
                        if (count === undefined) {
                          return expanded ? (
                            <button
                              type="button"
                              className="text-left underline decoration-dotted"
                              aria-expanded
                              onClick={() => toggleTaskRuns(task.id)}
                            >
                              Hide graded runs
                            </button>
                          ) : <span className="text-faint">—</span>;
                        }
                        if (count === 0) {
                          return expanded ? (
                            <button
                              type="button"
                              className="text-left underline decoration-dotted"
                              aria-expanded
                              onClick={() => toggleTaskRuns(task.id)}
                            >
                              Hide graded runs
                            </button>
                          ) : <span className="text-faint">0 graded runs</span>;
                        }
                        return (
                          <button
                            type="button"
                            className="text-left underline decoration-dotted"
                            aria-expanded={expanded}
                            onClick={() => toggleTaskRuns(task.id)}
                          >
                            {count} graded {count === 1 ? "run" : "runs"}
                          </button>
                        );
                      })()}
                    </td>
                    <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                      {task.difficulty ?? <span className="text-faint">—</span>}
                    </td>
                    <td className="px-3.5 py-2.5">
                      <span className="flex flex-wrap gap-1">
                        {task.appSlugs.length === 0 ? (
                          <span className="font-mono text-[11px] text-faint">—</span>
                        ) : (
                          task.appSlugs.map((slug) => <Chip key={slug}>{slug}</Chip>)
                        )}
                      </span>
                    </td>
                    <td
                      className="px-3.5 py-2.5 font-mono text-[11px] text-faint"
                      title={task.digest}
                    >
                      {task.digest.slice(0, 13)}…
                    </td>
                    <td className="px-3.5 py-2.5">
                      <span className="flex gap-1.5">
                        <Link href={`/tasks/${task.id}/inspect`}>
                          <Button size="sm">Inspect</Button>
                        </Link>
                        <Link href={`/tasks/${task.id}`}>
                          <Button size="sm" variant="ghost">
                            Run
                          </Button>
                        </Link>
                        {capabilities.canWrite ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            aria-label={`Fork ${task.org}/${task.name}`}
                            onClick={() =>
                              setForking({ count: 1, resolve: async () => [task] })
                            }
                          >
                            Fork
                          </Button>
                        ) : null}
                      </span>
                    </td>
                  </tr>
                  {runExpansion.has(task.id) ? (
                    <tr className="border-b border-border-soft bg-elev/50">
                      <td colSpan={8} className="px-3.5 py-2">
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
                      </td>
                    </tr>
                  ) : null}
                  </Fragment>
                ))}
              </tbody>
            </table>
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
      </>
      )}

      {/* Publication provenance remains visible in both benchmark views. */}
      {dataset.data ? (
        <dl className="grid max-w-2xl grid-cols-[150px_1fr] gap-x-3 gap-y-1 p-3.5 font-mono text-[11.5px]">
          {knownLicense(dataset.data.provenance.licenseExpression) ? (
            <Fragment>
              <dt className="text-faint">licence</dt>
              <dd>{dataset.data.provenance.licenseExpression}</dd>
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
const GRADED_RESULTS_POLL_INTERVAL_MS = 30_000;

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
