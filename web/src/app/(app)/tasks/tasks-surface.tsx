"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { AgentTraces } from "@/components/agent-traces";
import {
  CustomBenchmarkForm,
  EMPTY_BENCHMARK_FIELDS,
} from "@/components/custom-benchmark-form";
import { markRepoImportWrite, repoImportKeys, useFreeRepoSets } from "@/components/repo-imports";
import { RefinementSessions } from "@/components/refinement-sessions";
import { BUILDER } from "@/components/task-qa/builder";
import {
  isSelectable,
  type TaskSetSelection,
} from "@/components/task-set-table";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { Identity } from "@/contracts";
import { createNewDraft } from "@/data/authoring-client";
import { useChatAccess } from "@/data/chat-access";
import {
  createCustomBenchmark,
  type CustomBenchmarkFields,
} from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys, useCustomBenchmarks } from "@/data/custom-benchmarks-hooks";
import type { CorpusTask } from "@/data/dataset-client";
import { useInfiniteOwnTaskRows, useOwnTaskRows } from "@/data/hooks";
import { orgKeys, useOrgs } from "@/data/orgs-hooks";
import { linkRepoBenchmark, startRepoImport, type RepoImport } from "@/data/repo-sources-client";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

import { MAX_SUBSET_TASKS } from "../runs/benchmark-run-launcher";
import { sectionVisibleTo } from "../settings/settings-sections";
import { BenchmarksPane } from "./benchmarks-pane";
import { EvalsList } from "./evals-list";
import { SelectionRun } from "./selection-run";
import { type ExtraTasksSection } from "./tasks-extensions";
import { TasksPane } from "./tasks-pane";
import {
  benchmarksTabFrom,
  type CoreTasksSection,
  DEFAULT_TASKS_SECTION,
  isCoreTasksSection,
  TASKS_SECTIONS,
  tasksSectionHref,
  tasksTabFrom,
  verifyTasksSectionBodies,
  type TasksSection,
} from "./tasks-sections";
import { EXTRA_TASKS_SECTION_BODY } from "./tasks-surface-extensions";

/** Map extension section ids to their client panel renderers. */
export type TasksSectionBodies<K extends string = ExtraTasksSection> = Partial<
  Record<K, (tab: string | undefined) => React.ReactNode>
>;

verifyTasksSectionBodies(TASKS_SECTIONS, EXTRA_TASKS_SECTION_BODY);

const SECTION_FOLLOW_TARGETS: Record<CoreTasksSection, string | undefined> = {
  benchmarks: "tasks-custom-benchmarks",
  tasks: "tasks-table",
  evals: "tasks-evals",
  workflows: "tasks-agent-traces",
  "refinement-sessions": undefined,
};

/** Mount an extension section renderer in its own component fiber so hooks stay isolated. */
function ExtensionSectionBody({
  renderBody,
  tab,
}: {
  renderBody: (tab: string | undefined) => React.ReactNode;
  tab: string | undefined;
}) {
  return <>{renderBody(tab)}</>;
}

/** The forks beside the header's count, which covers only the caller's own tasks. */
function forkCount(total: number | undefined): string {
  return total ? ` · ${total} fork${total === 1 ? "" : "s"}` : "";
}

/** Render the Evaluations sidebar workspace keyed by the active viewer identity. */
export function TasksSurface({
  section = DEFAULT_TASKS_SECTION,
  tab,
}: {
  section?: TasksSection;
  tab?: string;
}) {
  const { identity, capabilities } = useIdentity();
  return (
    <IdentityTasksSurface
      key={identity.userId}
      identity={identity}
      capabilities={capabilities}
      section={section}
      tab={tab}
    />
  );
}

/** Evaluations shell holding the header, sidebar navigation, shared forms, and cross-table selection. */
function IdentityTasksSurface({
  identity,
  capabilities,
  section,
  tab,
}: {
  identity: Identity;
  capabilities: ModuleCapabilities;
  section: TasksSection;
  tab?: string;
}) {
  const router = useRouter();
  // The builder's launch switch decides who is offered it.
  const builder = useChatAccess(BUILDER.name);
  const [forkOffset, setForkOffset] = useState(0);
  /* My Tasks: the corpus lives under /benchmarks -- this page is the caller's
     own authored work (their id, contributed provenance), drafts included. */
  const tasksQuery = useInfiniteOwnTaskRows(identity.userId, 50, {
    provenance: "contributed",
  });
  /* Forks keep their parent's benchmark provenance, so they list apart. */
  const forks = useOwnTaskRows(identity.userId, forkOffset, 50, {
    provenance: "benchmark_reference",
    forked: true,
  });
  const benchmarks = useCustomBenchmarks(identity.userId);

  // One selection across loaded Evaluations and Forks pages, in the order it was made.
  const [picked, setPicked] = useState<ReadonlyMap<string, CorpusTask>>(new Map());
  const [selectionHeld, setSelectionHeld] = useState(false);

  // A pick is read from the live rows when they hold it, so one that turned unrunnable
  // since it was ticked stays ticked, to untick, but never reaches the run.
  const live = new Map(
    [...(tasksQuery.data?.items ?? []), ...(forks.data?.items ?? [])].map((task) => [task.id, task]),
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

  /** Create a blank task draft and open it in the authoring workbench. */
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

  const sectionCounts: Record<CoreTasksSection, number | undefined> = {
    benchmarks: benchmarks.data?.length,
    tasks: tasksQuery.data?.total,
    evals: undefined,
    workflows: undefined,
    "refinement-sessions": undefined,
  };
  const current = TASKS_SECTIONS.find(/** Match the active section metadata. */ (each) => each.id === section);

  /** Render the active Evaluations sidebar section body. */
  function renderSection() {
    if (current && !sectionVisibleTo(current.audience ?? "all", capabilities)) {
      return (
        <p role="status" className="mx-auto max-w-3xl p-4 text-[13px] text-muted">
          {current.label}: not available for this identity.
        </p>
      );
    }
    switch (section) {
      case "benchmarks":
        return (
          <BenchmarksPane
            identity={identity}
            benchmarks={benchmarks}
            initialTab={benchmarksTabFrom(tab)}
          />
        );
      case "tasks":
        return (
          <TasksPane
            identity={identity}
            capabilities={capabilities}
            initialTab={tasksTabFrom(tab)}
            tasksQuery={tasksQuery}
            forks={forks}
            setForkOffset={setForkOffset}
            selectionFor={selectionFor}
            unpick={unpick}
            selectionHeld={selectionHeld}
          />
        );
      case "evals":
        return <EvalsList userId={identity.userId} />;
      case "workflows":
        return (
          <section aria-label="Workflows" className="min-h-0">
            <AgentTraces />
          </section>
        );
      case "refinement-sessions":
        return <RefinementSessions userId={identity.userId} />;
      default: {
        const body = (EXTRA_TASKS_SECTION_BODY as TasksSectionBodies<string>)[section];
        return body ? <ExtensionSectionBody key={section} renderBody={body} tab={tab} /> : null;
      }
    }
  }

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_1fr] min-h-0 min-w-0 overflow-clip">
      <WorkspaceHeader
        sticky={false}
        title="Evaluations"
        description="This is where all your forked and custom evaluations go."
        actions={
          <>
            <span className="font-mono text-[11px] text-faint">
              {tasksQuery.data ? `${tasksQuery.data.total} tasks${forkCount(forks.data?.total)}` : "—"}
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
              <Link data-docs-target="tasks-build-agent" className="button-secondary" href="/tasks/build">
                Build with agent
              </Link>
            ) : null}
          </>
        }
      />

      <div className="grid min-h-0 min-w-0 grid-cols-1 grid-rows-[auto_1fr] md:grid-cols-[220px_minmax(0,1fr)] md:grid-rows-1 overflow-clip">
        <nav
          aria-label="Evaluations sections"
          className="flex gap-1 overflow-x-auto border-b border-border bg-panel/75 px-3 py-2 md:flex-col md:overflow-x-visible md:overflow-y-auto md:border-b-0 md:border-r md:px-2.5 md:py-3"
        >
          {TASKS_SECTIONS.filter(/** Hide sections the viewer cannot access. */ (each) =>
            sectionVisibleTo(each.audience ?? "all", capabilities),
          ).map((each) => {
            const active = section === each.id;
            const count = isCoreTasksSection(each.id) ? sectionCounts[each.id] : undefined;
            const followTarget = isCoreTasksSection(each.id) ? SECTION_FOLLOW_TARGETS[each.id] : undefined;
            return (
              // Review finding shown invalid (PR #4253): Links omit `docs`/`docsBlock` like `settings-surface.tsx`;
              // `DocsProvider.restore()` re-attaches them when open on the same path and keeps a closed dock closed.
              <Link
                key={each.id}
                href={tasksSectionHref(each.id)}
                data-docs-follow-target={followTarget}
                aria-current={active ? "page" : undefined}
                className={cn(
                  "flex shrink-0 items-center justify-between gap-2 whitespace-nowrap rounded-lg px-2.5 py-2 text-[12px] font-medium transition-colors",
                  active
                    ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_22%,transparent)]"
                    : "text-muted hover:bg-elev hover:text-text",
                )}
              >
                <span className="uppercase tracking-[0.06em]">{each.label}</span>
                {count !== undefined ? (
                  <>
                    {" "}
                    <span className="font-mono text-[10.5px] tabular-nums text-faint">{count}</span>
                  </>
                ) : null}
              </Link>
            );
          })}
        </nav>

        <div className="min-h-0 min-w-0 overflow-y-auto">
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
                      <option key={org.name} value={org.name}>
                        {org.displayName ?? org.name}
                      </option>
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

            {renderSection()}

            {!capabilities.canWrite ? (
              <p className="px-3.5 py-3 font-mono text-[11px] text-faint">
                Read-only identity — authoring is disabled.
              </p>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
}
