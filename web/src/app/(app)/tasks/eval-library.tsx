"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import Link from "next/link";
import { type ReactNode, useState } from "react";

import { RefinementAvailability } from "@/components/refinement-availability";
import { safeHttpsUrl } from "@/components/source-browser";
import { Chip } from "@/components/ui/chip";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EvalLibraryFilters,
  type EvalLibraryProject,
  type EvalLibraryTask,
  fetchEvalLibrary,
  refinementKeys,
} from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn, formatViewerDate } from "@/lib/utils";

import { EVAL_TASK_WORDS, EVAL_TYPE_WORDS } from "./eval-words";
import { plain } from "./evals-list";

type StatusValue = NonNullable<EvalLibraryFilters["status"]>;
type PublishedValue = NonNullable<EvalLibraryFilters["published"]>;
type FilesValue = NonNullable<EvalLibraryFilters["files"]>;

const STATUS_ORDER = Object.keys(EVAL_TASK_WORDS) as StatusValue[];

const PUBLISHED_OPTIONS: readonly (readonly [PublishedValue, string])[] = [
  ["published", "Published"],
  ["with_pr", "With pull request"],
  ["unpublished", "Unpublished"],
];

const FILES_OPTIONS: readonly (readonly [FilesValue, string])[] = [
  ["available", "Available"],
  ["still_running", "Still running"],
  ["files_lost", "Files lost"],
];

interface FilterState {
  readonly q: string;
  readonly project: string;
  readonly status: "" | StatusValue;
  readonly published: "" | PublishedValue;
  readonly files: "" | FilesValue;
}

const NO_FILTERS: FilterState = { q: "", project: "", status: "", published: "", files: "" };

/** Keep only the filters the list read accepts for the current state. */
function filtersOf(state: FilterState): EvalLibraryFilters {
  return {
    ...(state.q ? { q: state.q } : {}),
    ...(state.project ? { project: state.project } : {}),
    ...(state.status ? { status: state.status } : {}),
    ...(state.published ? { published: state.published } : {}),
    ...(state.files ? { files: state.files } : {}),
  };
}

/** Where one library task opens on its parent eval page. */
export function libraryTaskHref(task: Pick<EvalLibraryTask, "evalId" | "id">): string {
  return `/tasks/evals/${encodeURIComponent(task.evalId)}#task-${encodeURIComponent(task.id)}`;
}

/** Keep the unfiltered project choices, adding any project a filtered page names first. */
function mergeProjectChoices(
  base: readonly EvalLibraryProject[],
  extra: readonly EvalLibraryProject[],
): readonly EvalLibraryProject[] {
  const seen = new Set(base.map((project) => project.key));
  return [...base, ...extra.filter((project) => !seen.has(project.key))];
}

/** The Eval library section waits for service configuration before reading the caller's tasks. */
export function EvalLibrary({ userId }: { userId: string }) {
  return (
    <section
      aria-label="Eval library"
      data-docs-target="tasks-eval-library"
      tabIndex={-1}
      className="grid min-h-0 min-w-0 content-start gap-3"
    >
      <RefinementAvailability userId={userId}>
        <ConfiguredEvalLibrary userId={userId} />
      </RefinementAvailability>
    </section>
  );
}

/** Read and follow the caller's Eval library once refinement is configured. */
function ConfiguredEvalLibrary({ userId }: { userId: string }) {
  const [state, setState] = useState<FilterState>(NO_FILTERS);
  const filters = filtersOf(state);
  const filtered = Object.keys(filters).length > 0;
  const key = refinementKeys.evalLibrary(userId, filters);
  const unfilteredKey = refinementKeys.evalLibrary(userId);
  const list = useInfiniteQuery({
    queryKey: key,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => fetchEvalLibrary(filters, pageParam, signal),
    getNextPageParam: (page) => page.next ?? undefined,
    placeholderData: (previous) => previous,
  });
  // The service narrows project summaries to the active filters; keep its unfiltered page for the switcher.
  const unfiltered = useInfiniteQuery({
    queryKey: unfilteredKey,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => fetchEvalLibrary({}, pageParam, signal),
    getNextPageParam: (page) => page.next ?? undefined,
    enabled: filtered,
    staleTime: 30_000,
  });
  useLiveSubjects([liveSubject.refinementEvals(userId)], refinementKeys.evalLibraryAll(userId));
  useMarkContent(queryView(list, { keepsData: true }) === "content");
  /** Read the list again from the top. */
  const retry = () => void list.refetch();
  const pages = list.data?.pages ?? [];
  const tasks = pages.flatMap((page) => page.tasks);
  const status = list.error instanceof DatasetRequestError ? list.error.status : undefined;
  const fetchedProjects = pages[0]?.projects;
  const unfilteredProjects = unfiltered.data?.pages[0]?.projects;
  const projects = filtered || list.isPlaceholderData
    ? mergeProjectChoices(unfilteredProjects ?? [], fetchedProjects ?? [])
    : (fetchedProjects ?? []);
  let body: ReactNode = null;
  if (!list.data && list.isError) {
    body = <Failure text={status === 503 ? UNAVAILABLE : "Could not load your Eval library."} onRetry={retry} />;
  } else if (!list.data) {
    body = <p role="status" className="font-mono text-[11px] text-faint">Loading Eval library…</p>;
  } else {
    body = (
      <div className="grid min-w-0 gap-3" aria-busy={list.isPlaceholderData}>
        {list.isPlaceholderData ? (
          <p role="status" className="font-mono text-[11px] text-faint">Updating Eval library…</p>
        ) : null}
        {list.isError && !list.isFetchNextPageError ? (
          <Failure text="Could not refresh your Eval library." onRetry={retry} />
        ) : null}
        {tasks.length > 0 ? (
          <TaskGroups tasks={tasks} />
        ) : (
          <p className="font-mono text-[11px] text-faint">
            {filtered ? "No tasks match." : "No eval library tasks yet."}
          </p>
        )}
        {/* Retry reads the list again from the top, so a page never asks after a task that is gone. */}
        {list.isFetchNextPageError ? (
          <Failure text="Could not load more Eval library tasks." onRetry={retry} />
        ) : null}
        {list.hasNextPage ? (
          <button
            type="button"
            className="button-secondary justify-self-start"
            disabled={list.isFetching}
            onClick={() => void list.fetchNextPage({ cancelRefetch: false })}
          >
            Show more
          </button>
        ) : null}
      </div>
    );
  }
  return (
    <>
      <Filters value={state} onChange={setState} projects={projects} />
      {body}
    </>
  );
}

/** Search and filter controls for the Eval library; the search box commits on Enter or leaving it. */
function Filters({
  value,
  onChange,
  projects,
}: {
  value: FilterState;
  onChange: (next: FilterState) => void;
  projects: readonly EvalLibraryProject[];
}) {
  const [q, setQ] = useState(value.q);
  /** Apply the trimmed search text if it changed. */
  const commitQ = () => {
    const next = q.trim();
    setQ(next);
    if (next !== value.q) onChange({ ...value, q: next });
  };
  const field = "grid min-w-0 gap-1";
  const caption = "font-mono text-[10.5px] text-faint";
  const projectChoice =
    "flex min-w-0 flex-wrap items-baseline gap-x-1.5 rounded-lg border px-2.5 py-1.5 text-left text-[11.5px]";
  return (
    <div className="grid min-w-0 gap-2">
      <div
        role="search"
        aria-label="Eval library filters"
        className="grid grid-cols-2 gap-2 sm:grid-cols-[2fr_1fr_1fr_1fr]"
      >
        <label className={cn(field, "col-span-2 sm:col-span-1")}>
          <span className={caption}>Search</span>
          <input
            type="search"
            className="input w-full min-w-0 text-[12px]"
            placeholder="Task, eval or project"
            value={q}
            onChange={(event) => setQ(event.target.value)}
            onBlur={commitQ}
            onKeyDown={(event) => {
              if (event.key === "Enter") commitQ();
            }}
          />
        </label>
        <label className={field}>
          <span className={caption}>Status</span>
          <select
            className="input w-full min-w-0 text-[12px]"
            value={value.status}
            onChange={(event) => onChange({ ...value, status: event.target.value as FilterState["status"] })}
          >
            <option value="">All statuses</option>
            {STATUS_ORDER.map((option) => (
              <option key={option} value={option}>
                {EVAL_TASK_WORDS[option]?.[0] ?? plain(option)}
              </option>
            ))}
          </select>
        </label>
        <label className={field}>
          <span className={caption}>Published</span>
          <select
            className="input w-full min-w-0 text-[12px]"
            value={value.published}
            onChange={(event) => onChange({ ...value, published: event.target.value as FilterState["published"] })}
          >
            <option value="">All publications</option>
            {PUBLISHED_OPTIONS.map(([option, words]) => (
              <option key={option} value={option}>
                {words}
              </option>
            ))}
          </select>
        </label>
        <label className={field}>
          <span className={caption}>Files</span>
          <select
            className="input w-full min-w-0 text-[12px]"
            value={value.files}
            onChange={(event) => onChange({ ...value, files: event.target.value as FilterState["files"] })}
          >
            <option value="">All files</option>
            {FILES_OPTIONS.map(([option, words]) => (
              <option key={option} value={option}>
                {words}
              </option>
            ))}
          </select>
        </label>
      </div>
      {projects.length > 0 || value.project !== "" ? (
        <div role="group" aria-label="Projects" className="flex min-w-0 flex-wrap gap-2">
          <button
            type="button"
            aria-pressed={value.project === ""}
            className={cn(
              projectChoice,
              value.project === ""
                ? "border-accent bg-accent-dim text-accent"
                : "border-border bg-panel text-muted hover:border-accent/50 hover:text-text",
            )}
            onClick={() => onChange({ ...value, project: "" })}
          >
            All projects
          </button>
          {projects.map((project) => (
            <button
              key={project.key}
              type="button"
              aria-pressed={value.project === project.key}
              className={cn(
                projectChoice,
                value.project === project.key
                  ? "border-accent bg-accent-dim text-accent"
                  : "border-border bg-panel text-muted hover:border-accent/50 hover:text-text",
              )}
              onClick={() => onChange({ ...value, project: project.key })}
            >
              <span className="min-w-0 break-words text-[12px] font-medium">{project.label}</span>
              <span className="font-mono text-[10.5px] text-faint">{projectWords(project)}</span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** A project's task count and latest date, as its filter button shows them. */
function projectWords(project: EvalLibraryProject): string {
  const count = `${project.taskCount} ${project.taskCount === 1 ? "task" : "tasks"}`;
  return project.latestAt ? `${count} · ${formatViewerDate(project.latestAt)}` : count;
}

/** Group tasks by viewer-local day in API order. */
function TaskGroups({ tasks }: { tasks: readonly EvalLibraryTask[] }) {
  const groups = new Map<string, EvalLibraryTask[]>();
  for (const task of tasks) {
    const stamp = task.createdAt || task.updatedAt;
    const day = stamp ? formatViewerDate(stamp) : "Undated";
    const bucket = groups.get(day);
    if (bucket) bucket.push(task);
    else groups.set(day, [task]);
  }
  return (
    <div className="grid min-w-0 gap-4">
      {[...groups].map(([day, items]) => (
        <section key={day} aria-label={day} className="grid min-w-0 gap-1.5">
          <h2 className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">{day}</h2>
          <ul aria-label={`Eval library tasks ${day}`} className="surface-card divide-y divide-border-soft px-4">
            {items.map((task) => (
              <TaskRow key={task.id} task={task} />
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}

/** One library task: its name and status, project, org, kind, publication and file availability. */
function TaskRow({ task }: { task: EvalLibraryTask }) {
  const [statusWords, statusTone] = EVAL_TASK_WORDS[task.status] ?? [plain(task.status), "neutral"];
  const kind = task.type === null ? "" : (EVAL_TYPE_WORDS[task.type] ?? plain(task.type));
  const files = fileAvailability(task);
  return (
    <li className="grid min-w-0 gap-1.5 py-3">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <Link href={libraryTaskHref(task)} className="min-w-0 break-words text-[13px] font-medium hover:text-accent">
          {task.name}
        </Link>
        <Chip tone={statusTone}>{statusWords}</Chip>
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 font-mono text-[10.5px] text-faint">
        <span className="min-w-0 break-words">{task.project.label}</span>
        {task.org ? <span className="min-w-0 break-words">{task.org}</span> : null}
        {kind ? <span>{kind}</span> : null}
        <PublicationStatus task={task} />
        <span className={files.color}>{files.words}</span>
      </div>
    </li>
  );
}

/** The task's publication state, linking a confirmed public HTTPS pull request. */
function PublicationStatus({ task }: { task: EvalLibraryTask }) {
  const confirmed = task.publications.filter((publication) => !publication.unconfirmed);
  const pullRequest = confirmed
    .map((publication) => safeHttpsUrl(publication.pullRequest))
    .find((url): url is string => url !== null);
  if (pullRequest) {
    return (
      <span className="inline-flex min-w-0 flex-wrap items-center gap-x-1.5">
        <span className="text-ok">Published</span>
        <a className="break-all text-accent underline" href={pullRequest} target="_blank" rel="noreferrer">
          Pull request
        </a>
      </span>
    );
  }
  if (task.published || confirmed.length > 0) return <span className="text-ok">Published</span>;
  if (task.publications.some((publication) => publication.unconfirmed)) {
    return <span className="text-warn">Publication unconfirmed</span>;
  }
  return <span>Unpublished</span>;
}

/** How many files a task keeps, or why they are not available yet or any more. */
function fileAvailability(task: EvalLibraryTask): { readonly words: string; readonly color: string } {
  const { status, count } = task.files;
  if (status === "available") {
    if (count === 0) return { words: "No files", color: "text-muted" };
    return { words: `${count} ${count === 1 ? "file" : "files"}`, color: "text-muted" };
  }
  if (status === "still_running") return { words: "Files still running", color: "text-warn" };
  if (status === "files_lost") return { words: "Files lost", color: "text-err" };
  return { words: plain(status), color: "text-muted" };
}
