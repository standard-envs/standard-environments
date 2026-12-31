"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type KeyboardEvent, type MouseEvent, useEffect, useRef, useState } from "react";

import { DraftCard } from "@/components/draft-delete";
import { TileGrid } from "@/components/ui/tile-grid";
import { PersonName } from "@/components/person-name";
import { TaskDeleteMenu } from "@/components/task-delete";
import {
  benchmarkColumn,
  capabilityColumn,
  domainColumn,
  TaskRowActions,
  TaskSetTable,
  updatedColumn,
  type TaskSetSelection,
} from "@/components/task-set-table";
import type { Identity } from "@/contracts";
import type { CorpusTask } from "@/data/dataset-client";
import {
  useDraftList,
  useInfiniteOwnTaskRows,
  useOrganizationTasks,
  useOwnTaskRows,
} from "@/data/hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { type QueryView, queryView, useMarkContent } from "@/lib/page-reads";
import { replaceUrl } from "@/lib/url-view";
import { cn } from "@/lib/utils";
import type { ModuleCapabilities } from "@/modules/types";

import {
  OrganizationReadFailure,
  OrganizationTasksCard,
  useSharedOrganization,
} from "./organization-work";
import {
  DEFAULT_TASKS_TAB,
  TASKS_SUBTABS,
  tasksSectionHref,
  tasksTabFrom,
  tasksTabHref,
  type TasksTab,
} from "./tasks-sections";

type Row = { readonly task: CorpusTask };

/** Tasks category pane consolidating Tasks, Drafts, Forks, and conditional My organization tasks into sub-tabs. */
export function TasksPane({
  identity,
  capabilities,
  initialTab,
  tasksQuery,
  forks,
  setForkOffset,
  selectionFor,
  unpick,
  selectionHeld,
}: {
  identity: Identity;
  capabilities: ModuleCapabilities;
  initialTab: TasksTab;
  tasksQuery: ReturnType<typeof useInfiniteOwnTaskRows>;
  forks: ReturnType<typeof useOwnTaskRows>;
  setForkOffset: (offset: number) => void;
  selectionFor: (rows: readonly CorpusTask[], label: string) => TaskSetSelection;
  unpick: (taskId: string) => void;
  selectionHeld: boolean;
}) {
  const fromUrl = tasksTabFrom(useSearchParams().get("tab") ?? undefined);
  const [activeTab, setActiveTab] = useState<TasksTab>(fromUrl);
  const [seen, setSeen] = useState({ initialTab, fromUrl });
  if (seen.initialTab !== initialTab || seen.fromUrl !== fromUrl) {
    setSeen({ initialTab, fromUrl });
    setActiveTab(seen.initialTab !== initialTab ? initialTab : fromUrl);
  }

  /** Switch sub-tabs in place and mirror the choice in the URL without dropping unrelated query params. */
  function selectTab(nextTab: TasksTab) {
    if (typeof window !== "undefined") {
      replaceUrl(tasksTabHref(window.location.pathname, window.location.search, "tasks", nextTab));
    }
    setActiveTab(nextTab);
  }

  const {
    data, error, isPending, fetchNextPage, hasNextPage, isFetching, isError,
    isFetchingNextPage, isFetchNextPageError, refetch,
  } = tasksQuery;

  /* Drafts are private authoring state, never Task rows -- the task listing
     cannot surface them, so they arrive from their own endpoint. */
  const drafts = useDraftList(identity.userId);
  const sharedOrg = useSharedOrganization(identity);
  const [orgOffset, setOrgOffset] = useState(0);
  const [seenOrgId, setSeenOrgId] = useState(sharedOrg.sharedId);
  if (seenOrgId !== sharedOrg.sharedId) {
    setSeenOrgId(sharedOrg.sharedId);
    setOrgOffset(0);
  }
  const orgTasks = useOrganizationTasks(identity.userId, sharedOrg.sharedId, orgOffset, 50);
  const orgPage = sharedOrg.sharedId ? orgTasks.data : undefined;
  // A later page that empties steps back, since the paging goes with it.
  if (orgPage && orgPage.items.length === 0 && orgPage.offset > 0 && orgOffset === orgPage.offset) {
    setOrgOffset(Math.max(0, orgPage.offset - orgPage.limit));
  }

  let orgErrorRetry: (() => void) | undefined;
  if (sharedOrg.isError) orgErrorRetry = sharedOrg.refetch;
  else if (sharedOrg.sharedId && orgTasks.isError) {
    orgErrorRetry = /** Retry reading organization tasks. */ () => void orgTasks.refetch();
  }

  const hasOrgTasks = Boolean(orgPage && orgPage.total > 0);
  const tabCounts: Record<TasksTab, number | undefined> = {
    tasks: data?.total,
    drafts: drafts.data?.length,
    forks: forks.data?.total,
    organization: orgPage?.total,
  };
  const availableTabs = TASKS_SUBTABS.filter(/** Show My organization only when teammates have private tasks. */ (tab) => {
    if (tab.id === "organization") return hasOrgTasks;
    return true;
  });
  const selectedTab: TasksTab = availableTabs.some(
    /** Keep the active tab only while its category is available. */ (tab) => tab.id === activeTab,
  )
    ? activeTab
    : DEFAULT_TASKS_TAB;
  /** What each tab's own read has on screen; My organization shows only once it has rows. */
  const listRead: Record<TasksTab, QueryView> = {
    tasks: queryView(tasksQuery, { keepsData: true }),
    drafts: queryView(drafts),
    forks: queryView(forks),
    organization: "content",
  };
  useMarkContent(listRead[selectedTab] === "content");

  const taskViewport = useRef<HTMLDivElement>(null);
  const taskSentinel = useRef<HTMLDivElement>(null);

  /** Continue loading authored tasks when the sentinel approaches the viewport; disconnects off the Tasks tab. */
  useEffect(() => {
    if (selectedTab !== "tasks" || !taskViewport.current || !taskSentinel.current || !hasNextPage || isFetching || isError) {
      return;
    }
    if (typeof IntersectionObserver === "undefined") {
      if (
        taskViewport.current.clientHeight > 0 &&
        taskViewport.current.scrollHeight <= taskViewport.current.clientHeight
      ) {
        void fetchNextPage({ cancelRefetch: false });
      }
      return;
    }
    let active = true;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (active && entry.isIntersecting) void fetchNextPage({ cancelRefetch: false });
      },
      { root: taskViewport.current, rootMargin: "0px 0px 100px 0px" },
    );
    observer.observe(taskSentinel.current);
    return () => {
      active = false;
      observer.disconnect();
    };
  }, [selectedTab, fetchNextPage, hasNextPage, isFetching, isError]);

  // Names for the Author column and for orgs that are people, one request for the distinct ids.
  const people = usePersonNames([
    ...(capabilities.canWrite
      ? (data?.items ?? []).flatMap((task) => (task.contributorId ? [task.contributorId] : []))
      : []),
    ...[...(data?.items ?? []), ...(forks.data?.items ?? []), ...(drafts.data ?? [])].map((task) => task.org),
  ]);

  /** Switch in place on unmodified primary clicks while letting modified or middle clicks open the link. */
  function handleTabClick(event: MouseEvent<HTMLAnchorElement>, tabId: TasksTab) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    selectTab(tabId);
  }

  /** Allow Space to select a link-rendered tab, matching ViewTab keyboard behavior. */
  function handleTabKeyDown(event: KeyboardEvent<HTMLAnchorElement>, tabId: TasksTab) {
    if (event.key !== " ") return;
    event.preventDefault();
    selectTab(tabId);
  }

  /** Render the authored Tasks tab body using explicit branches instead of nested conditionals. */
  function renderTasksTab() {
    if (isPending) {
      return <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>;
    }
    if (error && !data) {
      return (
        <div role="alert" className="p-4 font-mono text-[11.5px] text-danger">
          {error.message}{" "}
          <button type="button" className="button-secondary" disabled={isFetching} onClick={() => void refetch()}>
            Retry tasks
          </button>
        </div>
      );
    }
    if (data?.items.length === 0) {
      return (
        <p data-docs-target="tasks-table" tabIndex={-1} className="surface-card p-5 font-mono text-[11.5px] text-faint">
          You haven&apos;t authored any tasks yet. Upload one with <code>se push</code> or fork a task
          from a <Link href="/benchmarks" className="underline">benchmark</Link>.
        </p>
      );
    }
    return (
      <div data-docs-target="tasks-table" tabIndex={-1} className="surface-card overflow-hidden">
        <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
          <span className="section-label">Tasks</span>
          <span className="font-mono text-[10.5px] text-faint">{data?.total ?? 0}</span>
        </div>
        <div
          ref={taskViewport}
          role="region"
          aria-label="Evaluations"
          tabIndex={0}
          className="max-h-[calc(100dvh-16rem)] overflow-auto"
          onScroll={(event) => {
            if (typeof IntersectionObserver !== "undefined") return;
            const element = event.currentTarget;
            if (
              element.scrollHeight - element.scrollTop - element.clientHeight <= 100 &&
              hasNextPage &&
              !isFetching &&
              !isError
            ) {
              void fetchNextPage({ cancelRefetch: false });
            }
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
              <button
                type="button"
                className="button-secondary"
                disabled={isFetching}
                onClick={() => {
                  void (isFetchNextPageError ? fetchNextPage({ cancelRefetch: false }) : refetch());
                }}
              >
                Retry tasks
              </button>
            </div>
          ) : null}
        </div>
      </div>
    );
  }

  /** Render the Drafts tab body at full pane height with loading, error, and empty states. */
  function renderDraftsTab() {
    if (drafts.isPending) {
      return <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>;
    }
    if (drafts.isError) {
      return (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your drafts.{" "}
          <button type="button" className="underline" onClick={/** Retry loading drafts. */ () => void drafts.refetch()}>
            Retry
          </button>
        </p>
      );
    }
    if (!drafts.data || drafts.data.length === 0) {
      return <p className="surface-card p-5 font-mono text-[11.5px] text-faint">No drafts yet.</p>;
    }
    return (
      <section aria-label="Drafts" className="surface-card mb-4 overflow-hidden">
        <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
          <span className="section-label">Drafts</span>
          <span className="font-mono text-[10.5px] text-faint">{drafts.data.length}</span>
        </div>
        <div role="region" aria-label="Draft cards" tabIndex={0}>
          <TileGrid as="ul" className="p-3">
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
          </TileGrid>
        </div>
      </section>
    );
  }

  /** Render the Forks tab body at full pane height with paging and loading, error, and empty states. */
  function renderForksTab() {
    if (forks.isPending) {
      return <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>;
    }
    if (forks.isError) {
      return (
        <p role="alert" className="mb-4 font-mono text-[11.5px] text-err">
          Could not load your forks.{" "}
          <button type="button" className="underline" onClick={/** Retry loading forks. */ () => void forks.refetch()}>
            Retry
          </button>
        </p>
      );
    }
    if (!forks.data || forks.data.total === 0) {
      return (
        <p data-docs-target="tasks-forks" tabIndex={-1} className="surface-card p-5 font-mono text-[11.5px] text-faint">
          No forks yet. Fork a task from a{" "}
          <Link href="/benchmarks" className="underline">
            benchmark
          </Link>
          .
        </p>
      );
    }
    const forkPage = forks.data;
    return (
      <section data-docs-target="tasks-forks" tabIndex={-1} aria-label="Forks" className="surface-card mb-4 overflow-hidden">
        <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
          <span className="section-label">Forks</span>
          <span className="font-mono text-[10.5px] text-faint">{forkPage.total}</span>
        </div>
        <div
          key={forkPage.offset}
          role="region"
          aria-label="Fork tasks"
          tabIndex={0}
          className="max-h-[calc(100dvh-16rem)] overflow-auto"
        >
          <TaskSetTable
            rows={forkPage.items.map((task) => ({ task }))}
            selection={selectionFor(forkPage.items, "Select this page of forks")}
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
        </div>
        {forkPage.total > forkPage.items.length ? (
          <nav
            aria-label="Fork pages"
            className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
          >
            <button
              type="button"
              className="button-secondary"
              disabled={forkPage.offset === 0}
              onClick={() => setForkOffset(Math.max(0, forkPage.offset - forkPage.limit))}
            >
              Previous forks
            </button>
            <button
              type="button"
              className="button-secondary"
              disabled={forkPage.offset + forkPage.items.length >= forkPage.total}
              onClick={() => setForkOffset(forkPage.offset + forkPage.limit)}
            >
              Next forks
            </button>
          </nav>
        ) : null}
      </section>
    );
  }

  return (
    <>
      {orgErrorRetry ? <OrganizationReadFailure retry={orgErrorRetry} /> : null}

      <div
        role="tablist"
        aria-label="Tasks views"
        className="mb-4 flex flex-wrap items-center gap-1 border-b border-border-soft pb-2"
      >
        {availableTabs.map((tab) => {
          const selected = selectedTab === tab.id;
          const count = tabCounts[tab.id];
          return (
            <a
              key={tab.id}
              role="tab"
              aria-selected={selected}
              href={tasksSectionHref("tasks", tab.id)}
              onClick={/** Switch tasks sub-tab in place. */ (event) => handleTabClick(event, tab.id)}
              onKeyDown={/** Select tasks sub-tab on Space. */ (event) => handleTabKeyDown(event, tab.id)}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-[12px] font-medium transition-colors",
                selected
                  ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_22%,transparent)]"
                  : "text-muted hover:bg-elev hover:text-text",
              )}
            >
              <span>{tab.label}</span>
              {count !== undefined ? (
                <>
                  {" "}
                  <span className="font-mono text-[10.5px] tabular-nums text-faint">{count}</span>
                </>
              ) : null}
            </a>
          );
        })}
      </div>

      {selectedTab === "tasks" ? renderTasksTab() : null}
      {selectedTab === "drafts" ? renderDraftsTab() : null}
      {selectedTab === "forks" ? renderForksTab() : null}
      {selectedTab === "organization" && orgPage && orgPage.total > 0 ? (
        <OrganizationTasksCard key={sharedOrg.sharedId} page={orgPage} onOffsetChange={setOrgOffset} />
      ) : null}
    </>
  );
}
