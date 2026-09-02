"use client";

import Link from "next/link";
import { Fragment, useState } from "react";

import { StateChip } from "@/components/state-chip";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  DERIVED_CORPUS_ID,
  qualifiedTaskName,
  type DatasetSummary,
} from "@/data/dataset-client";
import {
  useBenchmarkTaxonomyFacets,
  useBenchmarkTaskNames,
  useCorpusTasks,
  useDataset,
} from "@/data/hooks";
import { useRuns } from "@/data/runs-hooks";
import type { Run } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

import { BenchmarkRuns } from "../../runs/benchmark-runs";
import {
  BenchmarkRunLauncher,
  MAX_SUBSET_TASKS,
} from "../../runs/benchmark-run-launcher";
import { runHref } from "../../runs/run-link";

/* Selectable page size (principal, 2026-08-26): up to 500, matching the
   server's max_page_size — offering more than the API serves would clamp
   silently and lie about the window. */
const PAGE_SIZES = [50, 100, 200, 500] as const;

/**
 * The live wire already qualifies `name` with its own org prefix (see the
 * matching helper in `benchmarks-index.tsx`), so `name` is shown as-is when
 * it already contains a `/` rather than prepending `org` a second time.
 */
function qualifiedSlug(dataset: DatasetSummary): string {
  return dataset.name.includes("/") ? dataset.name : `${dataset.org}/${dataset.name}`;
}

type View = "tasks" | "runs";

const EMPTY_RUN_COUNTS: ReadonlyMap<string, number> = new Map();
const EMPTY_TASK_IDS: ReadonlySet<string> = new Set();

/**
 * One benchmark, its own domain/category breakdown, and every task in it.
 *
 * "They all need to be listed" is discharged here: the benchmark's own
 * corpus, paged, with a truthful count beside it. Search and taxonomy are the
 * *server's* filters (`routers/tasks.py` `q` / `domain`), never a client-side
 * pass — a filter that disagreed with `total` would make the count a lie.
 * `dataset_id` scopes both the task list and the taxonomy tallies to this
 * benchmark alone — no other benchmark's tasks or counts ever appear here.
 * The derived corpus row (`DERIVED_CORPUS_ID`) has no real dataset id to
 * scope by; it already *is* the whole corpus, so it is left unscoped.
 *
 * Initial taxonomy arrives from the server component rather than through
 * `useSearchParams`, which would drag a Suspense boundary in for two strings.
 */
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
  const { identity } = useIdentity();
  const [view, setView] = useState<View>(initialView);
  const [search, setSearch] = useState("");
  const [domain, setDomain] = useState(initialDomain);
  const [category, setCategory] = useState(initialCategory);
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0]);
  const [selectionState, setSelectionState] = useState(() => ({
    userId: identity.userId,
    allTasksSelected: false,
    selectedTaskIds: new Set<string>(),
  }));
  /* Which task's runs are unfolded inline (principal, 2026-08-26: the runs
     click shows THAT task's runs, not the whole Results tab). */
  const [expandedRuns, setExpandedRuns] = useState<string | null>(null);

  /**
   * Every filter change returns to the first page. A narrower filter can leave
   * the current offset past the end of the result, which renders an empty page
   * beside a non-zero total and no obvious way back.
   */
  function filter(next: { search?: string; domain?: string; category?: string }) {
    if (next.search !== undefined) setSearch(next.search);
    if (next.domain !== undefined) setDomain(next.domain);
    if (next.category !== undefined) setCategory(next.category);
    setOffset(0);
  }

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

  /**
   * The benchmark's own membership, for the Tasks view's Runs column.
   *
   * Not `tasks.data` above: that page is 50 rows wide and carries the user's
   * search and taxonomy filters, so it is a view of membership rather than
   * membership itself — scoping runs by it would hide every trial whose task
   * sits on another page or outside the current filter.
   *
   * The Runs tab no longer needs this: it asks the server for
   * `GET /runs?dataset=` and the server owns the membership join. Only the
   * per-task counts on the task list still read the bundled snapshot, which
   * is the corpus half the plan keeps until the live column reaches parity.
   */
  const scoped = datasetId !== DERIVED_CORPUS_ID;
  const membership = useBenchmarkTaskNames(datasetId, identity.userId, scoped);

  const page = tasks.data;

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
          allTasksSelected: false,
          selectedTaskIds: EMPTY_TASK_IDS,
        };
  const { allTasksSelected, selectedTaskIds } = activeSelection;
  const selectedTaskCount = allTasksSelected
    ? Math.max(0, totalTaskCount - selectedTaskIds.size)
    : selectedTaskIds.size;
  const canExcludeFromAll = Boolean(
    membership.data &&
      !membership.data.truncated &&
      membership.data.ids.size === totalTaskCount &&
      totalTaskCount <= MAX_SUBSET_TASKS,
  );
  const taskSelection =
    allTasksSelected && selectedTaskIds.size === 0
      ? ({ mode: "all" } as const)
      : ({
          mode: "subset",
          taskIds: allTasksSelected
            ? [...(membership.data?.ids ?? [])].filter(
                (id) => !selectedTaskIds.has(id),
              )
            : [...selectedTaskIds],
        } as const);

  function toggleTaskSelection(taskId: string) {
    setSelectionState((current) => {
      const currentAllTasksSelected =
        current.userId === identity.userId ? current.allTasksSelected : false;
      const currentTaskIds =
        current.userId === identity.userId
          ? current.selectedTaskIds
          : EMPTY_TASK_IDS;
      const next = new Set(currentTaskIds);
      if (currentAllTasksSelected) {
        if (!canExcludeFromAll) return current;
        if (next.has(taskId)) next.delete(taskId);
        else next.add(taskId);
      } else if (next.has(taskId)) next.delete(taskId);
      else if (next.size < MAX_SUBSET_TASKS) next.add(taskId);
      return {
        userId: identity.userId,
        allTasksSelected: currentAllTasksSelected,
        selectedTaskIds: next,
      };
    });
  }

  function toggleAllTasks() {
    setSelectionState((current) => ({
      userId: identity.userId,
      allTasksSelected:
        current.userId === identity.userId ? !current.allTasksSelected : true,
      selectedTaskIds: new Set(),
    }));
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

      {/* Tasks and Runs are two views of the same benchmark, not two places.
          The runs used to live at a top-level `/bench` beside this page,
          which said the bench was its own thing rather than something every
          benchmark has. The second tab was "Results" over the bundled trial
          snapshot until ruling 6 (2026-08-27) replaced it with the live runs
          view; a snapshot could not contain the run that started a minute
          ago, which is the run a reader opens this tab for. */}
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
            onClick={() => setView(id)}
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
        <BenchmarkRuns datasetId={datasetId} initialGroupId={initialGroupId} />
      ) : (
      <>
      {/* Membership is what the per-task Runs column below is scoped by, so
          a failed or truncated walk is reported here rather than silently
          drawing every row's run count as a dash. An empty state would read
          as "this benchmark has never been run", which is a different claim
          from "we could not read what it contains". */}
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

      {/* A benchmark with no domain data shows its tasks without that layer
          rather than a lone "all" chip that filters nothing. */}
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
          aria-label="Categories"
        >
          <span className="section-label mr-1">Category</span>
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

      {selectedTaskCount > 0 && datasetId !== DERIVED_CORPUS_ID ? (
        <BenchmarkRunLauncher
          datasetId={datasetId}
          devUserId={identity.userId}
          taskSelection={taskSelection}
          selectedTaskCount={selectedTaskCount}
          totalTaskCount={totalTaskCount}
        />
      ) : null}

      {!allTasksSelected &&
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
          <table
            aria-label="Benchmark tasks"
            className="w-full border-collapse text-[12.5px]"
          >
            <thead>
              <tr className="border-b border-border-soft text-left">
                {["Task", "Domain", "Category", "Runs", "Difficulty", "Apps", "Digest", ""].map(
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
                                input.indeterminate =
                                  selectedTaskCount > 0 &&
                                  selectedTaskCount < totalTaskCount;
                              }
                            }}
                            type="checkbox"
                            aria-label="Select all benchmark tasks"
                            checked={
                              allTasksSelected && selectedTaskIds.size === 0
                            }
                            onChange={toggleAllTasks}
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
                          allTasksSelected
                            ? !selectedTaskIds.has(task.id)
                            : selectedTaskIds.has(task.id)
                        }
                        disabled={
                          (allTasksSelected && !canExcludeFromAll) ||
                          (!allTasksSelected &&
                            !selectedTaskIds.has(task.id) &&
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
                      if (count === undefined) {
                        return <span className="text-faint">—</span>;
                      }
                      if (count === 0) {
                        return <span className="text-faint">0 runs</span>;
                      }
                      return (
                        <button
                          type="button"
                          className="text-left underline decoration-dotted"
                          aria-expanded={expandedRuns === task.id}
                          onClick={() =>
                            setExpandedRuns(
                              expandedRuns === task.id ? null : task.id,
                            )
                          }
                        >
                          {count} runs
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
                    </span>
                  </td>
                </tr>
                {expandedRuns === task.id ? (
                  <tr className="border-b border-border-soft bg-elev/50">
                    <td colSpan={8} className="px-3.5 py-2">
                      <TaskRunExpansion
                        taskId={task.id}
                        devUserId={identity.userId}
                      />
                    </td>
                  </tr>
                ) : null}
                </Fragment>
              ))}
            </tbody>
          </table>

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

      {/* Provenance is a fact about the publication, not about either view of
          it, so it sits outside the tab conditional and renders under both.
          It was briefly inside the Tasks branch, which hid the licence and
          upstream from anyone reading the runs. */}
      {dataset.data ? (
        <dl className="grid max-w-2xl grid-cols-[150px_1fr] gap-x-3 gap-y-1 p-3.5 font-mono text-[11.5px]">
          <dt className="text-faint">licence</dt>
          <dd>{dataset.data.provenance.licenseExpression}</dd>
          <dt className="text-faint">licence source</dt>
          <dd>{dataset.data.provenance.licenseSource ?? "—"}</dd>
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
    </div>
  );
}

interface LeaderboardRow {
  readonly key: string;
  readonly agent: string;
  readonly model: string;
  readonly reward: number;
  readonly attempts: number;
  readonly latest: string;
}

function liveLeaderboard(runs: readonly Run[]): readonly LeaderboardRow[] {
  const groups = new Map<
    string,
    { agent: string; model: string; rewards: number[]; attempts: number; latest: string }
  >();
  for (const run of runs) {
    const agent = run.agent ?? "—";
    const model = run.model ?? "runtime default";
    const key = `${agent}\u0000${model}`;
    const current = groups.get(key) ?? {
      agent,
      model,
      rewards: [],
      attempts: 0,
      latest: "",
    };
    current.attempts += 1;
    if (run.reward !== null) current.rewards.push(run.reward);
    if (run.submittedAt > current.latest) current.latest = run.submittedAt;
    groups.set(key, current);
  }
  return [...groups.entries()]
    .filter(([, group]) => group.rewards.length > 0)
    .map(([key, group]) => ({
      key,
      agent: group.agent,
      model: group.model,
      reward: Math.max(...group.rewards),
      attempts: group.attempts,
      latest: group.latest,
    }))
    .sort((left, right) =>
      right.reward - left.reward || left.key.localeCompare(right.key),
    );
}

function TaskRunExpansion({
  taskId,
  devUserId,
}: {
  taskId: string;
  devUserId: string;
}) {
  const runs = useRuns(devUserId, {
    taskId,
    sort: "submitted_at",
    order: "desc",
    limit: 200,
  });
  if (runs.error) {
    return <p role="alert" className="text-err">{runs.error.message}</p>;
  }
  if (runs.data === undefined) return <p className="text-faint">loading…</p>;
  if (runs.data === null) return <p className="text-faint">Live runs unavailable.</p>;

  const recent = runs.data.items.slice(0, 10);
  const leaderboard = liveLeaderboard(runs.data.items);
  return (
    <div className="grid gap-3 font-mono text-[11.5px]">
      <section>
        <h3 className="section-label mb-1">recent activity</h3>
        <div className="grid gap-1">
          {recent.map((run) => {
            const href = runHref(run, devUserId);
            const content = (
              <>
                <span className="text-muted">{run.model ?? "runtime default"}</span>
                <span className="text-faint">{run.agent ?? "—"}</span>
                <span className="text-faint">{run.status}</span>
                <span className="text-faint">{run.submittedAt.slice(0, 10)}</span>
              </>
            );
            return href ? (
              <Link
                key={run.jobId}
                href={href}
                className="flex items-center gap-3 hover:underline"
              >
                {content}
              </Link>
            ) : (
              <div key={run.jobId} className="flex items-center gap-3">
                {content}
              </div>
            );
          })}
        </div>
      </section>

      {leaderboard.length > 0 ? (
        <section>
          <h3 className="section-label mb-1">leaderboard</h3>
          <div className="grid gap-1">
            {leaderboard.map((row) => (
              <div key={row.key} className="flex items-center gap-3">
                <span className="text-muted">{row.model}</span>
                <span className="text-faint">{row.agent}</span>
                <span className="text-ok">{row.reward.toFixed(2)}</span>
                <span className="text-faint">{row.attempts} attempts</span>
                <span className="text-faint">latest {row.latest.slice(0, 10)}</span>
              </div>
            ))}
          </div>
        </section>
      ) : null}
    </div>
  );
}
