"use client";

import { FourRowScroll } from "@/components/four-row-scroll";
import { rawTitle } from "@/components/task-label";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Chip } from "@/components/ui/chip";
import { usePersonNames } from "@/data/person-names-hooks";
import { useActiveRuns } from "@/data/runs-hooks";
import type { Run, RunQuery } from "@/data/runs-client";

import { runDestination, runLogsDestination, type RunDestination } from "./run-link";
import { RunDestinationControl, useRunNavigation } from "./run-navigation";
import { RunTask, runTaskLabel } from "./runs-table";
import { displayRunModels } from "@/data/runs-client";
import { modelOrFallback } from "@/lib/team-run";
import { formatViewerTimestamp } from "@/lib/utils";

/**
 * Runs in flight, aggregated benchmark → task → runs.
 *
 * "Where it has the in progress run which is also aggregated by benchmark
 * then task and all active runs under the task show which you can click on
 * and re enter" (principal item 4, 2026-08-27). This is that shape, and it
 * sits above the table on every surface that shows both, which is how
 * "in-progress first" is expressed — not as a sort key that a reader can
 * change out from under themselves.
 *
 * Whose runs appear is the server's predicate, never this component's: own
 * runs always, plus runs on PUBLIC tasks. A run on a private or unpublished
 * task never becomes a global activity row — "anything private by nature
 * shouldn't be included, including a user's unpublished tasks he or she is
 * testing" (principal, 2026-08-27).
 *
 * A run whose benchmark or task is unknown is grouped under a named
 * placeholder rather than dropped: an unattributed run in flight is exactly
 * the run someone is looking for.
 */

const NO_BENCHMARK = "(no benchmark)";

interface TaskGroup {
  readonly key: string;
  readonly label: string;
  readonly runs: readonly Run[];
}

interface BenchmarkGroup {
  readonly key: string;
  readonly tasks: readonly TaskGroup[];
  readonly count: number;
}

/** Exported for its own test: the aggregation is the feature, not a detail. */
export function groupRunsByBenchmark(
  runs: readonly Run[],
): readonly BenchmarkGroup[] {
  const byBenchmark = new Map<string, Map<string, Run[]>>();
  for (const run of runs) {
    const benchmark = run.dataset ?? NO_BENCHMARK;
    const task = runTaskLabel(run);
    const tasks = byBenchmark.get(benchmark) ?? new Map<string, Run[]>();
    tasks.set(task, [...(tasks.get(task) ?? []), run]);
    byBenchmark.set(benchmark, tasks);
  }

  return [...byBenchmark.entries()]
    .map(([key, tasks]) => ({
      key,
      tasks: [...tasks.entries()]
        .map(([task, taskRuns]) => ({
          key: `${key}/${task}`,
          label: task,
          // Newest first inside a task: the run someone just started is the
          // one they are looking for.
          runs: [...taskRuns].sort((a, b) =>
            b.submittedAt.localeCompare(a.submittedAt),
          ),
        }))
        .sort((a, b) => a.label.localeCompare(b.label)),
      count: [...tasks.values()].reduce((total, rows) => total + rows.length, 0),
    }))
    .sort((a, b) => a.key.localeCompare(b.key));
}

/** Group active runs into independently scrollable benchmark, task, and run lists. */
export function RunsActivity({
  devUserId,
  scope,
}: {
  devUserId: string;
  scope: RunQuery;
}) {
  const active = useActiveRuns(devUserId, scope);
  const page = active.data;
  const navigation = useRunNavigation(devUserId, JSON.stringify(scope), active.error ? undefined : page?.items);
  const people = usePersonNames((page?.items ?? []).flatMap((run) => (run.org ? [run.org] : [])));
  const groups = groupRunsByBenchmark(page?.items ?? []);

  return (
    <section onClickCapture={navigation.followTrial} className="surface-card m-4 mb-0 overflow-hidden sm:m-5 sm:mb-0">
      <div className="flex items-center gap-2.5 px-3.5 py-2">
        <span className="section-label">in progress</span>
        <span className="font-mono text-[11px] text-faint">
          {/* "in flight", not "running": the active set includes pending
              rows, whose chips honestly say so (Devin, PR 102). */}
          {page ? `${page.total} in flight` : "—"}
        </span>
      </div>

      {active.error ? (
        <p role="alert" className="px-3.5 pb-3 font-mono text-[11.5px] text-err">
          {active.error.message}
        </p>
      ) : page === undefined ? (
        <p className="px-3.5 pb-3 font-mono text-[11.5px] text-faint">loading…</p>
      ) : page === null ? (
        <UnavailablePanel endpoint="GET /runs/active">
          Every run in flight right now — yours, plus everyone else&apos;s on a
          public task — grouped by benchmark and task, each one clickable to
          re-enter the live view.
        </UnavailablePanel>
      ) : groups.length === 0 ? (
        <p className="px-3.5 pb-3 font-mono text-[11.5px] text-faint">
          Nothing is running right now.
        </p>
      ) : (
        <div className="px-3.5 pb-3">
          <FourRowScroll label="In-progress benchmarks" rowSelector=":scope > div > [data-active-benchmark]">
          <div className="grid gap-2">
          {groups.map((group) => (
            // eslint-disable-next-line tiles/tile-card -- Each benchmark groups task and run rows in the scrolling list.
            <div
              key={group.key}
              data-active-benchmark
              className="surface-card overflow-hidden"
            >
              <header className="flex items-center gap-2 border-b border-border-soft bg-elev px-3 py-1.5">
                <h3 className="font-mono text-[12px] font-medium">
                  {group.key}
                </h3>
                <div className="flex-1" />
                <span className="font-mono text-[11px] text-faint">
                  {group.count} in flight
                </span>
              </header>
              <FourRowScroll label={`${group.key} tasks`} rowSelector=":scope > div > [data-active-task]">
              {/* Review: FourRowScroll observes this wrapper's natural height as task rows change.
                  Its capped viewport can keep the same height while the rows grow or shrink. */}
              <div>
              {group.tasks.map((task) => (
                <div key={task.key} data-active-task className="border-b border-border-soft last:border-b-0">
                  <div
                    className="px-3 pt-2 font-mono text-[11.5px] text-muted"
                    title={task.runs[0]!.org && task.runs[0]!.taskName ? rawTitle(task.runs[0]!.org, task.runs[0]!.taskName, people.data) : undefined}
                  >
                    <RunTask run={task.runs[0]!} people={people.data} />
                  </div>
                  <div className="px-3 pb-2">
                  <FourRowScroll label={`${task.label} active runs`} rowSelector=":scope > ul > li">
                  <ul>
                    {task.runs.map((run) => (
                      <ActiveRunRow key={run.jobId} run={run} devUserId={devUserId}
                        onOpen={(destination) => void navigation.open(run.jobId, destination)}
                        notice={navigation.notice?.intent.runId === run.jobId ? navigation.notice.text : undefined} />
                    ))}
                  </ul>
                  </FourRowScroll>
                  </div>
                </div>
              ))}
              </div>
              </FourRowScroll>
            </div>
          ))}
          </div>
          </FourRowScroll>
        </div>
      )}
    </section>
  );
}

/** Show live status with a link only when a readable destination exists. */
function ActiveRunRow({ run, devUserId, onOpen, notice }: {
  run: Run; devUserId: string; onOpen: (destination: RunDestination | null) => void; notice?: string;
}) {
  const destination = runDestination(run, devUserId);
  const logs = runLogsDestination(run, devUserId);
  const detail = (
    <>
      <Chip
        tone={
          run.status === "running" && (run.stage ?? "running") === "running"
            ? "accent"
            : run.stage === "grading"
              ? "accent"
              : "neutral"
        }
      >
        {run.stage ?? run.status}
      </Chip>
      <span className="font-mono text-[11.5px] text-muted">
        {run.agent ?? "—"}
      </span>
      <span className="font-mono text-[11px] text-faint">
        {modelOrFallback(run.agent, displayRunModels(run.model), "runtime default")}
      </span>
      <div className="flex-1" />
      <span className="font-mono text-[11px] text-faint">
        <time
          dateTime={run.startedAt ?? run.submittedAt}
          suppressHydrationWarning
        >
          {formatViewerTimestamp(run.startedAt ?? run.submittedAt)}
        </time>
      </span>
    </>
  );

  return (
    <li className="py-0.5">
      {destination ? (
        <RunDestinationControl destination={destination} onOpen={onOpen}
          className="flex w-full flex-wrap items-center gap-2 rounded px-1 py-1 text-left hover:bg-elev">
          {detail}
        </RunDestinationControl>
      ) : (
        <span
          className="flex flex-wrap items-center gap-2 px-1 py-1"
          title="No trial is available to open from this row."
        >
          {detail}
          <Chip>activity</Chip>
        </span>
      )}
      {logs && <RunDestinationControl destination={logs} onOpen={onOpen} className="px-1 text-xs text-muted underline">Execution logs</RunDestinationControl>}
      {notice && <p role="status" className="px-1 text-xs text-warn">{notice}</p>}
    </li>
  );
}
