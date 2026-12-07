"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";

import { AgentTraces } from "@/components/agent-traces";
import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import { DraftCard } from "@/components/draft-delete";
import { FourRowScroll } from "@/components/four-row-scroll";
import { PersonName } from "@/components/person-name";
import { TaskDeleteMenu } from "@/components/task-delete";
import {
  CustomBenchmarkForm,
  EMPTY_BENCHMARK_FIELDS,
} from "@/components/custom-benchmark-form";
import { markRepoImportWrite, repoImportKeys, useFreeRepoSets } from "@/components/repo-imports";
import {
  benchmarkColumn,
  capabilityColumn,
  domainColumn,
  isSelectable,
  TaskRowActions,
  TaskSetTable,
  type TaskSetColumn,
  type TaskSetSelection,
} from "@/components/task-set-table";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { Identity } from "@/contracts";
import { createNewDraft } from "@/data/authoring-client";
import {
  createCustomBenchmark,
  type CustomBenchmarkFields,
} from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys, useCustomBenchmarks, useSharedBenchmarks } from "@/data/custom-benchmarks-hooks";
import type { CorpusTask } from "@/data/dataset-client";
import { useDraftList, useInfiniteOwnTaskRows, useOwnTaskRows } from "@/data/hooks";
import { orgKeys, useOrgs } from "@/data/orgs-hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { linkRepoBenchmark, startRepoImport, type RepoImport } from "@/data/repo-sources-client";
import { BUILDER } from "@/components/task-qa/builder";
import { useChatAccess } from "@/data/chat-access";
import { useIdentity } from "@/lib/identity";
import { formatRelative } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

import { MAX_SUBSET_TASKS } from "../runs/benchmark-run-launcher";
import { SelectionRun } from "./selection-run";

type Row = { readonly task: CorpusTask };

/** When a version was made, as the tables show it. */
function updatedColumn(): TaskSetColumn<Row> {
  return {
    heading: "Updated",
    cell: (row) => formatRelative(row.task.createdAt),
    cellClassName: "px-3.5 py-2.5 font-mono text-[11px] text-faint",
  };
}

/** The forks beside the header's count, which covers only the caller's own tasks. */
function forkCount(total: number | undefined): string {
  return total ? ` · ${total} fork${total === 1 ? "" : "s"}` : "";
}

/** Section header bar with count and a page-local collapse toggle button. */
function SectionHeaderBar({
  label,
  count,
  section,
  collapsed,
  controlsId,
  onToggle,
}: {
  label: string;
  count: number;
  section: string;
  collapsed: boolean;
  controlsId: string;
  onToggle: () => void;
}) {
  return (
    <div
      className={`flex items-center gap-2 bg-elev/65 px-4 py-2 ${
        collapsed ? "" : "border-b border-border-soft"
      }`}
    >
      <span className="section-label">{label}</span>
      <span className="font-mono text-[10.5px] text-faint">{count}</span>
      <button
        type="button"
        aria-expanded={!collapsed}
        aria-controls={controlsId}
        onClick={onToggle}
        className="button-secondary ml-auto min-h-0 gap-1 px-2.5 py-1 text-[11px] font-medium text-muted hover:text-text"
      >
        {collapsed ? `Expand ${section}` : `Collapse ${section}`}
        <svg
          aria-hidden="true"
          viewBox="0 0 16 16"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          className="h-3.5 w-3.5"
        >
          <path d={collapsed ? "m4 6 4 4 4-4" : "m4 10 4-4 4 4"} />
        </svg>
      </button>
    </div>
  );
}

export default function TasksPage() {
  const { identity, capabilities } = useIdentity();
  return (
    <IdentityTasksPage
      key={identity.userId}
      identity={identity}
      capabilities={capabilities}
    />
  );
}

/** The caller's own tasks, drafts and forks, with the New task and custom benchmark
 *  forms; a benchmark made with a repository is linked to it and its import started. */
function IdentityTasksPage({
  identity,
  capabilities,
}: {
  identity: Identity;
  capabilities: ModuleCapabilities;
}) {
  const router = useRouter();
  // The builder's launch switch decides who is offered it.
  const builder = useChatAccess(BUILDER.name);
  const [forkOffset, setForkOffset] = useState(0);
  /* My Tasks: the corpus lives under /benchmarks — this page is the caller's
     own authored work (their id, contributed provenance), drafts included. */
  const {
    data, error, isPending, fetchNextPage, hasNextPage, isFetching, isError,
    isFetchingNextPage, isFetchNextPageError, refetch,
  } = useInfiniteOwnTaskRows(identity.userId, 50, {
    provenance: "contributed",
  });
  const taskViewport = useRef<HTMLDivElement>(null);
  const taskSentinel = useRef<HTMLDivElement>(null);
  const [collapsedDrafts, setCollapsedDrafts] = useState(false);
  const [collapsedForks, setCollapsedForks] = useState(false);
  const [collapsedTasks, setCollapsedTasks] = useState(false);
  const draftsBodyId = useId();
  const forksBodyId = useId();
  const tasksBodyId = useId();

  /** Continue when the sentinel approaches the four-row viewport, one request at a time. */
  useEffect(() => {
    if (collapsedTasks || !taskViewport.current || !taskSentinel.current || !hasNextPage || isFetching || isError) return;
    if (typeof IntersectionObserver === "undefined") {
      if (taskViewport.current.clientHeight > 0
        && taskViewport.current.scrollHeight <= taskViewport.current.clientHeight) {
        void fetchNextPage({ cancelRefetch: false });
      }
      return;
    }
    let active = true;
    const observer = new IntersectionObserver(([entry]) => {
      if (active && entry.isIntersecting) void fetchNextPage({ cancelRefetch: false });
    }, { root: taskViewport.current, rootMargin: "0px 0px 100px 0px" });
    observer.observe(taskSentinel.current);
    return () => {
      active = false;
      observer.disconnect();
    };
  }, [collapsedTasks, fetchNextPage, hasNextPage, isFetching, isError]);

  /* Drafts are private authoring state, never Task rows -- the task listing
     cannot surface them, so they arrive from their own endpoint. */
  const drafts = useDraftList(identity.userId);
  /* Forks keep their parent's benchmark provenance, so they list apart. */
  const forks = useOwnTaskRows(identity.userId, forkOffset, 50, {
    provenance: "benchmark_reference",
    forked: true,
  });
  // Names for the Author column and for orgs that are people, one request for the distinct ids.
  // GET /tasks filters Task.contributor_id to this viewer, so appending pages adds no creator id.
  // Review: a per-id cache is unmeasured; the client chunks 100 ids per call and the hook keeps shown names.
  // An appended page that brings a never-seen org refetches the set, so Author cells show a dash for that one
  // request; the org names stay. It is rare (these are the viewer's own tasks) and splitting the query costs a call.
  const people = usePersonNames([
    ...(capabilities.canWrite
      ? (data?.items ?? []).flatMap((task) => task.contributorId ? [task.contributorId] : [])
      : []),
    ...[...(data?.items ?? []), ...(forks.data?.items ?? []), ...(drafts.data ?? [])].map((task) => task.org),
  ]);
  // One selection across loaded Evaluations and Forks pages, in the order it was made.
  const [picked, setPicked] = useState<ReadonlyMap<string, CorpusTask>>(new Map());
  const [selectionHeld, setSelectionHeld] = useState(false);

  // A pick is read from the live rows when they hold it, so one that turned unrunnable
  // since it was ticked stays ticked, to untick, but never reaches the run.
  const live = new Map(
    [...(data?.items ?? []), ...(forks.data?.items ?? [])].map((task) => [task.id, task]),
  );
  // May pass the cap when a blocked pick runs again beside its replacement; the run
  // section then refuses to configure until one is unticked.
  const runnablePicks = [...picked]
    .map(([id, task]) => live.get(id) ?? task)
    .filter(isSelectable);
  // Frozen from the start of a create or launch until the picks next change: a
  // refetch would remount the run section, dropping the request or its shown result.
  const [held, setHeld] = useState<{
    readonly picks: readonly CorpusTask[];
    readonly of: ReadonlyMap<string, CorpusTask>;
  }>();
  if (selectionHeld && !held) setHeld({ picks: runnablePicks, of: picked });
  if (!selectionHeld && held && held.of !== picked) setHeld(undefined);
  const shownPicks = held?.picks ?? runnablePicks;

  /** Drops a deleted version from the run selection, so it never reaches a launch. */
  function unpick(taskId: string) {
    setPicked((current) => {
      if (!current.has(taskId)) return current;
      const next = new Map(current);
      next.delete(taskId);
      return next;
    });
  }

  // A delete that empties a later Forks page steps back, since the empty state hides paging.
  if (forks.data && forks.data.items.length === 0 && forks.data.offset > 0 && forkOffset === forks.data.offset) {
    setForkOffset(Math.max(0, forks.data.offset - forks.data.limit));
  }

  /** Checkbox state for one table's loaded rows; the cap counts both tables together. */
  function selectionFor(rows: readonly CorpusTask[], label: string): TaskSetSelection {
    const selectable = rows.filter(isSelectable);
    const unpicked = selectable.filter((task) => !picked.has(task.id));
    // A pick that turned unrunnable still counts here, so the header can clear it,
    // but not against the cap: only runnable picks reach the run.
    const pickedHere = rows.filter((task) => picked.has(task.id)).length;
    const room = MAX_SUBSET_TASKS - runnablePicks.length;
    const fits = unpicked.length <= room;
    return {
      isSelected: (taskId) => picked.has(taskId),
      isDisabled: (taskId) => selectionHeld || (!picked.has(taskId) && room <= 0),
      onToggle: (taskId) => {
        if (selectionHeld) return;
        const task = rows.find((row) => row.id === taskId);
        setPicked((current) => {
          const next = new Map(current);
          if (next.has(taskId)) next.delete(taskId);
          else if (task && room > 0) next.set(taskId, task);
          return next;
        });
      },
      header: {
        label,
        checked: selectable.length > 0 && unpicked.length === 0,
        indeterminate: pickedHere > 0 && (unpicked.length > 0 || selectable.length === 0),
        disabled:
          selectionHeld ||
          (pickedHere === 0 && (selectable.length === 0 || !fits)),
        title: fits ? undefined : `A run holds at most ${MAX_SUBSET_TASKS} tasks.`,
        onToggle: () =>
          setPicked((current) => {
            const next = new Map(current);
            // A page that cannot all fit, or is all picked, is cleared instead.
            if (unpicked.length === 0 || !fits) for (const task of rows) next.delete(task.id);
            else for (const task of unpicked) next.set(task.id, task);
            return next;
          }),
      },
    };
  }
  const [isCreating, setIsCreating] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [createOrg, setCreateOrg] = useState(identity.userId);
  const [createName, setCreateName] = useState("");
  const orgs = useOrgs(identity.userId);
  const [createError, setCreateError] = useState<string>();
  const createController = useRef<AbortController | undefined>(undefined);
  const benchmarkController = useRef<AbortController | undefined>(undefined);
  const queryClient = useQueryClient();
  const benchmarks = useCustomBenchmarks(identity.userId);
  const sharedBenchmarks = useSharedBenchmarks(identity.userId);
  const [benchmarkOpen, setBenchmarkOpen] = useState(false);
  const [benchmarkFields, setBenchmarkFields] =
    useState<CustomBenchmarkFields>(EMPTY_BENCHMARK_FIELDS);
  const [benchmarkBusy, setBenchmarkBusy] = useState(false);
  const [benchmarkError, setBenchmarkError] = useState<string>();
  // A repository fills the benchmark from its committed evals instead of forks.
  const [benchmarkRepo, setBenchmarkRepo] = useState("");
  const repoSets = useFreeRepoSets(benchmarkOpen);
  const repoSources = repoSets.sources;
  // Set when the benchmark exists but its repository link or import did not start.
  const [createdId, setCreatedId] = useState<string>();
  // One create at a time: each navigates when it lands, so two would race.
  // A selection's benchmark create counts too, so no create navigates away from it.
  const creatingAny = isCreating || benchmarkBusy || selectionHeld;

  /** Creates a custom benchmark and opens it; a refusal shows under the form. */
  async function submitBenchmark(fields: CustomBenchmarkFields) {
    if (creatingAny) return;
    const controller = new AbortController();
    benchmarkController.current?.abort();
    benchmarkController.current = controller;
    setBenchmarkBusy(true);
    setBenchmarkError(undefined);
    try {
      const created = await createCustomBenchmark(fields, controller.signal);
      void queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.all(identity.userId) });
      if (benchmarkRepo) {
        // The picker's value names the repository and the eval set the benchmark follows.
        const [sourceId, setPath] = JSON.parse(benchmarkRepo) as [string, string];
        let step = "could not link the repository";
        try {
          await linkRepoBenchmark(sourceId, created.benchmarkId, setPath);
          step = "its import did not start";
          const started = await startRepoImport(sourceId, setPath);
          markRepoImportWrite(identity.userId, sourceId, setPath, started);
          if (started.manifest_path !== setPath) {
            markRepoImportWrite(identity.userId, sourceId, started.manifest_path, started);
          }
          // The benchmark page then sees it running and rereads its members on finish.
          queryClient.setQueryData(
            repoImportKeys.setImports(identity.userId, sourceId, setPath),
            (earlier: RepoImport[] | undefined) => [started, ...(earlier ?? [])],
          );
        } catch (error) {
          // The benchmark exists: name it and which step failed, never re-create it.
          if (controller.signal.aborted) return;
          setCreatedId(created.benchmarkId);
          setBenchmarkError(
            `Created the benchmark, but ${step}: ${
              error instanceof Error ? error.message : "request failed"
            }`,
          );
          setBenchmarkBusy(false);
          return;
        } finally {
          void queryClient.invalidateQueries({
            queryKey: repoImportKeys.sources(identity.userId),
          });
        }
      }
      if (!controller.signal.aborted) router.push(`/benchmarks/custom/${created.benchmarkId}`);
    } catch (error) {
      if (controller.signal.aborted) return;
      setBenchmarkError(error instanceof Error ? error.message : "Create request failed");
      setBenchmarkBusy(false);
    }
  }

  // Leaving the page aborts a pending create, so neither one navigates the reader back.
  useEffect(
    () => () => {
      createController.current?.abort();
      benchmarkController.current?.abort();
    },
    [],
  );

  async function submitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (creatingAny || !createName) return;
    const controller = new AbortController();
    createController.current?.abort();
    createController.current = controller;
    setIsCreating(true);
    setCreateError(undefined);
    try {
      const result = await createNewDraft(
        createOrg,
        createName,
        "",
        controller.signal,
      );
      if (controller.signal.aborted) return;
      // A draft under an unused org claims it, so the org list is stale now.
      void queryClient.invalidateQueries({ queryKey: orgKeys.own(identity.userId) });
      router.push(`/tasks/drafts/${result.draftId}`);
    } catch (createRequestError) {
      setCreateError(
        createRequestError instanceof Error
          ? createRequestError.message
          : "Create request failed",
      );
    } finally {
      if (!controller.signal.aborted) setIsCreating(false);
    }
  }

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Evaluations"
        description="This is where all your forked and custom evaluations go."
        actions={
          <>
            <span className="font-mono text-[11px] text-faint">
              {data ? `${data.total} tasks${forkCount(forks.data?.total)}` : "—"}
            </span>
            {capabilities.canWrite ? (
              <button
                type="button"
                data-docs-target="tasks-new-draft"
                className="button-primary"
                disabled={creatingAny}
                onClick={() => {
                  setCreateOpen((open) => !open);
                  setCreateError(undefined);
                }}
              >
                <span aria-hidden="true">+</span> New task
              </button>
            ) : null}
            {capabilities.canWrite ? (
              <button
                type="button"
                data-docs-target="tasks-create-benchmark"
                className="button-secondary"
                disabled={creatingAny}
                onClick={() => {
                  setBenchmarkOpen((open) => !open);
                  // A closed form starts over, so an earlier benchmark or repository
                  // never carries into the next create.
                  setCreatedId(undefined);
                  setBenchmarkRepo("");
                  setBenchmarkError(undefined);
                }}
              >
                Create custom benchmark
              </button>
            ) : null}
            {capabilities.canWrite && builder.shown ? (
              <Link data-docs-target="tasks-build-agent" className="button-secondary" href="/tasks/build">Build with agent</Link>
            ) : null}
          </>
        }
      />

      <div className="mx-auto max-w-[1440px] p-4 sm:p-5">

      {createOpen && capabilities.canWrite ? (
        <form
          className="surface-card mb-4 grid max-w-md gap-3 p-4"
          onSubmit={submitCreate}
        >
          <p className="font-mono text-[11px] text-muted">
            A new draft opens in the workbench; nothing is published until it
            passes the validity gate and you publish it.
          </p>
          <label className="grid gap-1 text-[11.5px]">
            <span className="section-label">org</span>
            <input
              className="input"
              value={createOrg}
              onChange={(event) => setCreateOrg(event.target.value)}
              list="your-orgs"
              required
            />
            {/* Your orgs; an unused name becomes yours when the draft is created. */}
            <datalist id="your-orgs">
              {(orgs.data?.orgs ?? []).map((org) => (
                <option key={org.name} value={org.name}>{org.displayName ?? org.name}</option>
              ))}
            </datalist>
          </label>
          <label className="grid gap-1 text-[11.5px]">
            <span className="section-label">name</span>
            <input
              className="input"
              value={createName}
              onChange={(event) => setCreateName(event.target.value)}
              placeholder="my-first-task"
              required
            />
          </label>
          {createError ? (
            <p role="alert" className="font-mono text-[11.5px] text-danger">
              {createError}
            </p>
          ) : null}
          <div className="flex gap-2">
            <button type="submit" className="button-primary" disabled={creatingAny}>
              {isCreating ? "Creating…" : "Create draft"}
            </button>
            <button
              type="button"
              className="button-secondary"
              onClick={() => setCreateOpen(false)}
            >
              Cancel
            </button>
          </div>
        </form>
      ) : null}

      {benchmarkOpen && capabilities.canWrite ? (
        <section
          aria-label="New custom benchmark"
          className="surface-card mb-4 grid max-w-xl gap-3 p-4"
        >
          <p className="font-mono text-[11px] text-muted">
            A private benchmark you fill by forking tasks from any benchmark, or from a
            connected repository&apos;s committed evals.
          </p>
          <label className="grid gap-1 text-[11.5px]">
            <span className="section-label">repository</span>
            <select
              aria-label="Repository"
              className="input max-w-xs"
              value={benchmarkRepo}
              disabled={creatingAny}
              onChange={(event) => setBenchmarkRepo(event.target.value)}
            >
              <option value="">None: fill it by forking</option>
              {repoSets.free.map(({ source, set }) => (
                <option
                  key={`${source.source_id}:${set.path}`}
                  value={JSON.stringify([source.source_id, set.path])}
                >
                  {set.path === source.manifest_path
                    ? source.full_name
                    : `${source.full_name} · ${set.path}`}
                </option>
              ))}
            </select>
            {repoSets.reading ? (
              <span className="font-mono text-[10.5px] text-faint">
                Reading each repository&apos;s eval sets…
              </span>
            ) : null}
            {repoSources.error && !repoSources.data ? (
              <span role="alert" className="font-mono text-[10.5px] text-warn">
                Your repositories could not be read.{" "}
                <button
                  type="button"
                  className="underline"
                  onClick={() => void repoSources.refetch()}
                >
                  Retry
                </button>
              </span>
            ) : null}
            {repoSets.unread.length > 0 ? (
              <span role="alert" className="font-mono text-[10.5px] text-warn">
                Could not read the eval sets of{" "}
                {repoSets.unread.map((source) => source.full_name).join(", ")}.{" "}
                <button type="button" className="underline" onClick={repoSets.retry}>
                  Retry
                </button>
              </span>
            ) : null}
            <span className="font-mono text-[10.5px] text-faint">
              Its evals are imported at the newest commit and kept current; connect
              repositories in Settings › Repositories.
            </span>
          </label>
          <CustomBenchmarkForm
            value={benchmarkFields}
            onChange={setBenchmarkFields}
            onSubmit={(fields) => void submitBenchmark(fields)}
            onCancel={() => {
              setBenchmarkOpen(false);
              setCreatedId(undefined);
              setBenchmarkRepo("");
            }}
            submitLabel={benchmarkBusy ? "Creating…" : "Create benchmark"}
            busy={creatingAny || createdId !== undefined}
            error={benchmarkError}
          />
          {createdId ? (
            <Link
              href={`/benchmarks/custom/${createdId}`}
              className="font-mono text-[11.5px] text-accent underline"
            >
              Open the benchmark
            </Link>
          ) : null}
        </section>
      ) : null}

      {benchmarks.isError ? (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your benchmarks.{" "}
          <button type="button" className="underline" onClick={() => void benchmarks.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {benchmarks.data ? (
        <section data-docs-target="tasks-custom-benchmarks" tabIndex={-1} aria-label="My benchmarks" className="surface-card mb-4 overflow-hidden">
          <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <span className="section-label">My benchmarks</span>
            <span className="font-mono text-[10.5px] text-faint">
              {benchmarks.data.length}
            </span>
          </div>
          {/* Mounted even when empty: it keeps a partial delete's note after the last card goes. */}
          <CustomBenchmarkCards benchmarks={benchmarks.data} />
          {benchmarks.data.length > 0 ? null : (
            <p className="px-4 py-3 font-mono text-[11px] text-faint">
              No custom benchmarks yet. Fork tasks from a{" "}
              <Link href="/benchmarks" className="underline">
                benchmark
              </Link>{" "}
              into a new one, or create one here.
            </p>
          )}
        </section>
      ) : null}

      {sharedBenchmarks.isError ? (
        <p role="alert" className="mb-4 text-err">Could not load shared benchmarks. <button className="underline" onClick={() => void sharedBenchmarks.refetch()}>Retry</button></p>
      ) : null}
      {sharedBenchmarks.data && sharedBenchmarks.data.length > 0 ? (
        <section aria-label="Shared with me" className="surface-card mb-4 overflow-hidden">
          <h2 className="section-label border-b border-border-soft px-4 py-2.5">Shared with me</h2>
          <CustomBenchmarkCards benchmarks={sharedBenchmarks.data} />
        </section>
      ) : null}

      {drafts.data && drafts.data.length > 0 ? (
        <section aria-label="Drafts" className="surface-card mb-4 overflow-hidden">
          <SectionHeaderBar
            label="Drafts"
            count={drafts.data.length}
            section="drafts"
            collapsed={collapsedDrafts}
            controlsId={draftsBodyId}
            onToggle={() => setCollapsedDrafts((value) => !value)}
          />
          <div id={draftsBodyId} hidden={collapsedDrafts}>
            {/* Review (Code rule 12), shown invalid: FourRowScroll sets only CSS scroll height to match
                Forks/Evaluations (#2167, 2026-11-17); all drafts stay rendered and scrollable with no cap. */}
            <FourRowScroll label="Draft cards" rowSelector="li[data-draft-row]" grid>
              <ul className="grid gap-2 p-3 sm:grid-cols-2 lg:grid-cols-3">
                {drafts.data.map((draft) => (
                  <DraftCard
                    key={draft.draftId}
                    draft={draft}
                    canDelete={capabilities.canWrite}
                    onDeleted={(taskIds) => taskIds.forEach(unpick)}
                    held={selectionHeld}
                    people={people.data}
                  />
                ))}
              </ul>
            </FourRowScroll>
          </div>
        </section>
      ) : null}

      <AgentTraces />

      {picked.size > 0 ? (
        <SelectionRun
          key={shownPicks.map((task) => task.id).join()}
          devUserId={identity.userId}
          tasks={shownPicks}
          onClear={() => setPicked(new Map())}
          onBusyChange={setSelectionHeld}
          canCreate={capabilities.canWrite}
          locked={isCreating || benchmarkBusy}
        />
      ) : null}

      {forks.isError ? (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your forks.{" "}
          <button type="button" className="underline" onClick={() => void forks.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {forks.data && forks.data.total > 0 ? (
        <section data-docs-target="tasks-forks" tabIndex={-1} aria-label="Forks" className="surface-card mb-4 overflow-hidden">
          <SectionHeaderBar
            label="Forks"
            count={forks.data.total}
            section="forks"
            collapsed={collapsedForks}
            controlsId={forksBodyId}
            onToggle={() => setCollapsedForks((value) => !value)}
          />
          <div id={forksBodyId} hidden={collapsedForks}>
            <FourRowScroll key={forks.data.offset} label="Fork tasks">
              <TaskSetTable
                rows={forks.data.items.map((task) => ({ task }))}
                selection={selectionFor(forks.data.items, "Select this page of forks")}
                columns={[benchmarkColumn(), domainColumn(), capabilityColumn(), updatedColumn()]}
                actions={({ task }) => (
                  <span className="flex items-center gap-1.5">
                    <TaskRowActions task={task} canFork={false} onFork={() => undefined} />
                    {capabilities.canWrite ? <TaskDeleteMenu task={task} onDeleted={unpick} held={selectionHeld} /> : null}
                  </span>
                )}
                ariaLabel="Forks"
                scrollContained
                people={people.data}
              />
            </FourRowScroll>
            {forks.data.total > forks.data.items.length ? (
              <nav
                aria-label="Fork pages"
                className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
              >
                <button
                  type="button"
                  className="button-secondary"
                  disabled={forks.data.offset === 0}
                  onClick={() => setForkOffset(Math.max(0, forks.data.offset - forks.data.limit))}
                >
                  Previous forks
                </button>
                <button
                  type="button"
                  className="button-secondary"
                  disabled={forks.data.offset + forks.data.items.length >= forks.data.total}
                  onClick={() => setForkOffset(forks.data.offset + forks.data.limit)}
                >
                  Next forks
                </button>
              </nav>
            ) : null}
          </div>
        </section>
      ) : null}

      {isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : error && !data ? (
        <div role="alert" className="p-4 font-mono text-[11.5px] text-danger">
          {error.message}{" "}
          <button type="button" className="button-secondary" disabled={isFetching} onClick={() => void refetch()}>
            Retry tasks
          </button>
        </div>
      ) : data?.items.length === 0 ? (
        <p data-docs-target="tasks-table" tabIndex={-1} className="surface-card p-5 font-mono text-[11.5px] text-faint">
          You haven&apos;t authored any tasks yet. Create one, or fork a task
          from a <Link href="/benchmarks" className="underline">benchmark</Link>.
        </p>
      ) : (
        <div data-docs-target="tasks-table" tabIndex={-1} className="surface-card overflow-hidden">
          <SectionHeaderBar
            label="Tasks"
            count={data?.total ?? 0}
            section="tasks"
            collapsed={collapsedTasks}
            controlsId={tasksBodyId}
            onToggle={() => setCollapsedTasks((value) => !value)}
          />
          <div id={tasksBodyId} hidden={collapsedTasks}>
            <FourRowScroll
              label="Evaluations"
              viewportRef={taskViewport}
              onScroll={(event) => {
                if (typeof IntersectionObserver !== "undefined") return;
                const element = event.currentTarget;
                if (element.scrollHeight - element.scrollTop - element.clientHeight <= 100
                  && hasNextPage && !isFetching && !isError) void fetchNextPage({ cancelRefetch: false });
              }}
            >
              <TaskSetTable
                rows={(data?.items ?? []).map((task) => ({ task }))}
                  selection={selectionFor(data?.items ?? [], "Select loaded tasks")}
                columns={[
                  domainColumn(),
                  capabilityColumn(),
                  updatedColumn(),
                  ...(capabilities.canWrite
                    ? [{
                        heading: "Author",
                        cell: (row: Row) => (
                          <PersonName
                            person={row.task.contributorId ? people.data?.get(row.task.contributorId) : undefined}
                            settled={people.isSuccess && row.task.contributorId !== undefined}
                          />
                        ),
                      }]
                    : []),
                ]}
                actions={({ task }) => (
                  <span className="flex items-center gap-1.5">
                    <TaskRowActions task={task} canFork={false} onFork={() => undefined} />
                    {capabilities.canWrite ? <TaskDeleteMenu task={task} onDeleted={unpick} held={selectionHeld} /> : null}
                  </span>
                )}
                ariaLabel="Evaluations"
                scrollContained
                people={people.data}
              />
              <div ref={taskSentinel} aria-hidden="true" className="h-px" />
              {isFetchingNextPage ? <p role="status" className="p-3 font-mono text-[11px] text-faint">Loading more tasks…</p> : null}
              {error ? (
                <div role="alert" className="p-3 font-mono text-[11.5px] text-danger">
                  {error.message}{" "}
                  <button type="button" className="button-secondary" disabled={isFetching} onClick={() => {
                    void (isFetchNextPageError ? fetchNextPage({ cancelRefetch: false }) : refetch());
                  }}>
                    Retry tasks
                  </button>
                </div>
              ) : null}
            </FourRowScroll>
          </div>
        </div>
      )}

      {!capabilities.canWrite ? (
        <p className="px-3.5 py-3 font-mono text-[11px] text-faint">
          Read-only identity — authoring is disabled.
        </p>
      ) : null}
      </div>
    </div>
  );
}
