"use client";

import { useInfiniteQuery, useQuery, type QueryObserverResult } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useState } from "react";

import { Chip } from "@/components/ui/chip";
import {
  endWorkflowRun,
  fetchWorkflowRun,
  fetchWorkflowRuns,
  workflowKeys,
  type WorkflowRun,
} from "@/data/workflow-runs-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { formatWorkflowRunCostParts } from "@/lib/retained-metrics";
import { formatRelative } from "@/lib/utils";

import { hideable, HideOffLanes, LaneHeading } from "./workflow-lane-controls";
import type { WorkflowRefinement } from "./workflow-refinement";

/** How many runs one page asks for, matching the route's own default. */
const PAGE_LIMIT = 50;

/** A workflow's runs, grouped by lane, newest first, re-read when a run starts or ends. */
export function WorkflowRuns({
  workflowId,
  userId,
  owned,
  onRuns,
  refinement,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  /** Told how many runs the first page holds, so the row can drop "No uploads yet". */
  onRuns?: (count: number) => void;
  /** What the refinement service holds of the workflow, where it is set up and has answered. */
  refinement?: WorkflowRefinement | null;
}) {
  const key = workflowKeys.runs(userId, workflowId);
  const list = useInfiniteQuery({
    queryKey: key,
    initialPageParam: undefined as string | undefined,
    queryFn: async ({ pageParam, signal }) => ({
      runs: await fetchWorkflowRuns(workflowId, pageParam, signal),
      readAt: Date.now(),
    }),
    getNextPageParam: (page) =>
      page.runs.length === PAGE_LIMIT ? page.runs[page.runs.length - 1]?.run_id : undefined,
  });
  useLiveSubjects(
    [liveSubject.traceFolder(workflowId), owned ? liveSubject.gatewayCalls(userId) : null],
    key,
  );
  const count = list.data?.pages[0]?.runs.length;
  useEffect(() => {
    if (count !== undefined) onRuns?.(count);
  }, [count, onRuns]);

  if (list.isError && !list.data) {
    return (
      <p className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
        Could not load this workflow&apos;s runs.
        <button type="button" className="button-secondary" onClick={() => void list.refetch()}>
          Retry
        </button>
      </p>
    );
  }
  if (!list.data) return <p className="font-mono text-[11px] text-faint">Loading runs…</p>;
  const runs = list.data.pages.flatMap((page) => page.runs);
  const readAtByRun = new Map<string, number>();
  for (const page of list.data.pages) {
    for (const run of page.runs) {
      readAtByRun.set(run.run_id, Math.max(readAtByRun.get(run.run_id) ?? 0, page.readAt));
    }
  }
  const records = refinement?.records;
  const grouped = lanesOf(runs);
  const ran = new Set(grouped.map((lane) => lane.name));
  // A lane the service has a record of and no loaded run is listed after the rest.
  const lanes = [
    ...grouped,
    ...(records?.lanes ?? []).filter((lane) => !ran.has(lane.name)).map((lane) => ({ name: lane.name, runs: [] })),
  ];
  const off = records && owned ? lanes.filter((lane) => hideable(lane, records)) : [];
  const hideOff = owned && (records?.workflow?.hideOff ?? false);
  // Nothing is hidden before the rounds are read: a plan waiting for review must stay in sight.
  const shown = hideOff && records?.rounds ? lanes.filter((lane) => !off.includes(lane)) : lanes;
  if (lanes.length === 0 && !list.isError) {
    return <p className="font-mono text-[11px] text-faint">No runs yet.</p>;
  }
  return (
    <div className="space-y-2">
      {list.isError ? (
        <p className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          Could not refresh this workflow&apos;s runs.
          <button type="button" className="button-secondary" onClick={() => void list.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {hideOff || off.length > 0 ? (
        <HideOffLanes workflowId={workflowId} userId={userId} hideOff={hideOff} count={off.length} />
      ) : null}
      {shown.length === 0 && off.length > 0 ? (
        <p className="font-mono text-[11px] text-faint">Every lane is off: untick Hide to see them.</p>
      ) : null}
      {shown.map((lane) => (
        <section key={lane.name} aria-label={`${lane.name} lane`}>
          {records ? (
            <LaneHeading workflowId={workflowId} userId={userId} name={lane.name} records={records} owned={owned} />
          ) : (
            <h4 className="font-mono text-[10.5px] text-muted">{lane.name}</h4>
          )}
          <ul className="space-y-1">
            {lane.runs.map((run) => (
              <WorkflowRunRow
                key={run.run_id}
                run={run}
                userId={userId}
                owned={owned}
                seededAt={readAtByRun.get(run.run_id) ?? list.dataUpdatedAt}
              />
            ))}
          </ul>
        </section>
      ))}
      {list.hasNextPage ? (
        <button
          type="button"
          className="button-secondary"
          disabled={list.isFetchingNextPage}
          onClick={() => void list.fetchNextPage()}
        >
          Show more
        </button>
      ) : null}
    </div>
  );
}

/** One lane and its runs, lanes ordered by their newest run. */
function lanesOf(runs: readonly WorkflowRun[]): { name: string; runs: WorkflowRun[] }[] {
  const byLane = new Map<string, WorkflowRun[]>();
  for (const run of runs) {
    const lane = byLane.get(run.lane) ?? [];
    lane.push(run);
    byLane.set(run.lane, lane);
  }
  return [...byLane.entries()]
    .map(([name, laneRuns]) => ({
      name,
      runs: [...laneRuns].sort((a, b) => b.started_at.localeCompare(a.started_at)),
    }))
    .sort((a, b) => (b.runs[0]?.started_at ?? "").localeCompare(a.runs[0]?.started_at ?? ""));
}

/** One run: its name, state, sessions, tokens, last event and, for the owner, End run. */
function WorkflowRunRow({
  run,
  userId,
  owned,
  seededAt,
}: {
  run: WorkflowRun;
  userId: string;
  owned: boolean;
  seededAt: number;
}) {
  // A separate root from the list, so a list re-read does not refetch every open run.
  const key = ["workflow-run-row", userId, run.workflow_id, run.run_id];
  const detail = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowRun(run.workflow_id, run.run_id, signal),
    initialData: run,
    initialDataUpdatedAt: seededAt,
    staleTime: Infinity,
  });
  const shown = newer(run, seededAt, detail) ?? run;
  // The value on screen, not the single-run read: a folder notice can reopen a run
  // the row last read as ended, and that row has to hear its own updates again.
  useLiveSubjects(shown.ended_at === null ? [liveSubject.traceRun(run.run_id)] : [], key);
  return (
    <li aria-label={shown.name} className="flex flex-wrap items-center gap-2">
      <Link
        className="text-[12.5px] font-medium"
        href={`/tasks/workflows/${run.workflow_id}/runs/${run.run_id}`}
      >
        {shown.name}
      </Link>
      <Chip tone={shown.ended_at ? "ok" : "accent"}>{shown.ended_at ? "ended" : "running"}</Chip>
      <span className="font-mono text-[10.5px] text-faint">
        {shown.session_count === 1 ? "1 session" : `${shown.session_count} sessions`}
        {shown.total_tokens !== null ? ` · ${shown.total_tokens.toLocaleString()} tokens` : ""}
        {formatWorkflowRunCostParts(shown).map((part) => ` · ${part}`).join("")}
        {` · ${formatRelative(shown.last_event_at)}`}
      </span>
      {owned && shown.ended_at === null ? (
        <EndRun workflowId={run.workflow_id} lane={run.lane} name={run.name} />
      ) : null}
    </li>
  );
}

/** The list row or the single-run read, whichever was written later. */
function newer(
  run: WorkflowRun,
  seededAt: number,
  detail: QueryObserverResult<WorkflowRun>,
): WorkflowRun | undefined {
  if (detail.data === undefined) return run;
  return detail.dataUpdatedAt >= seededAt ? detail.data : run;
}

/** Close a run here. It does not stop the agent: steps it still sends are saved. */
export function EndRun({
  workflowId,
  lane,
  name,
  onEnded,
}: {
  workflowId: string;
  lane: string;
  name: string;
  onEnded?: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  /** Ask the server to end the run. One that already ended answers with its first time. */
  async function confirm() {
    setBusy(true);
    setFailed(false);
    try {
      await endWorkflowRun(workflowId, lane, name);
      setConfirming(false);
      onEnded?.();
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  if (!confirming) {
    return (
      <button type="button" className="button-secondary ml-auto" onClick={() => setConfirming(true)}>
        End run
      </button>
    );
  }
  return (
    <span className="ml-auto flex flex-wrap items-center gap-2">
      <span className="text-[11px] text-muted">
        This closes the run here. It does not stop the agent: steps it still sends are saved.
      </span>
      <button
        type="button"
        className="button-secondary"
        disabled={busy}
        onClick={() => {
          setConfirming(false);
          setFailed(false);
        }}
      >
        Cancel
      </button>
      <button type="button" className="button-danger" disabled={busy} onClick={() => void confirm()}>
        End run
      </button>
      {failed ? <span role="alert" className="text-[11px] text-err">Could not end this run.</span> : null}
    </span>
  );
}
