"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useState } from "react";

import { Chip } from "@/components/ui/chip";
import {
  endWorkflowRun,
  fetchWorkflowRuns,
  workflowKeys,
  type WorkflowRun,
} from "@/data/workflow-runs-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { formatRelative } from "@/lib/utils";

/** How many runs one page asks for, matching the route's own default. */
const PAGE_LIMIT = 50;

/** A workflow's runs, grouped by lane, newest first, re-read when a run starts or ends. */
export function WorkflowRuns({
  workflowId,
  userId,
  owned,
  onRuns,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  /** Told how many runs the first page holds, so the row can drop "No uploads yet". */
  onRuns?: (count: number) => void;
}) {
  const key = workflowKeys.runs(userId, workflowId);
  const queryClient = useQueryClient();
  const [pages, setPages] = useState(1);
  const list = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowRuns(workflowId, undefined, signal),
  });
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  const count = list.data?.length;
  useEffect(() => {
    if (count !== undefined) onRuns?.(count);
  }, [count, onRuns]);

  /** Re-read every page now shown, so a run ending past the first page leaves "running". */
  const rereadShown = () => {
    void queryClient.invalidateQueries({ queryKey: key });
    for (let index = 1; index < pages; index += 1) {
      void queryClient.invalidateQueries({ queryKey: [...key, index] });
    }
  };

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
  if (list.data.length === 0) {
    return (
      <p className="font-mono text-[11px] text-faint">
        No runs yet. {owned ? "Setup above shows how a run starts." : ""}
      </p>
    );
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
      <WorkflowRunPages
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        firstPage={list.data}
        pages={pages}
        onEnded={rereadShown}
      />
      {list.data.length === PAGE_LIMIT ? (
        <button type="button" className="button-secondary" onClick={() => setPages((shown) => shown + 1)}>
          Show more
        </button>
      ) : null}
    </div>
  );
}

/** The first page plus each page Show more asked for, grouped into lanes. */
function WorkflowRunPages({
  workflowId,
  userId,
  owned,
  firstPage,
  pages,
  onEnded,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  firstPage: WorkflowRun[];
  pages: number;
  onEnded: () => void;
}) {
  const key = workflowKeys.runs(userId, workflowId);
  const rest = useQuery({
    queryKey: [...key, pages],
    queryFn: ({ signal }) => loadPages(workflowId, firstPage, pages, signal),
    enabled: pages > 1,
  });
  return (
    <>
      {lanesOf(pagesOf(firstPage, rest.data ?? [])).map((lane) => (
        <section key={lane.name} aria-label={`${lane.name} lane`}>
          <h4 className="font-mono text-[10.5px] text-muted">{lane.name}</h4>
          <ul className="space-y-1">
            {lane.runs.map(({ run, before }) => (
              <WorkflowRunRow
                key={run.run_id}
                run={run}
                userId={userId}
                before={before}
                owned={owned}
                onEnded={onEnded}
              />
            ))}
          </ul>
        </section>
      ))}
      {rest.isError ? (
        <p className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          Could not load more runs.
          <button type="button" className="button-secondary" onClick={() => void rest.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
    </>
  );
}

/** The pages after the first, each starting after the last run of the one before it. */
async function loadPages(
  workflowId: string,
  firstPage: readonly WorkflowRun[],
  pages: number,
  signal?: AbortSignal,
): Promise<WorkflowRun[]> {
  const loaded: WorkflowRun[] = [];
  let before = firstPage[firstPage.length - 1]?.run_id;
  for (let index = 1; index < pages && before; index += 1) {
    const page = await fetchWorkflowRuns(workflowId, before, signal);
    loaded.push(...page);
    if (page.length < PAGE_LIMIT) break;
    before = page[page.length - 1]?.run_id;
  }
  return loaded;
}

/** Each run with the cursor of the page it was loaded from, so a refresh asks for that page. */
function pagesOf(
  firstPage: readonly WorkflowRun[],
  rest: readonly WorkflowRun[],
): { run: WorkflowRun; before?: string }[] {
  const placed: { run: WorkflowRun; before?: string }[] = firstPage.map((run) => ({ run }));
  let cursor = firstPage[firstPage.length - 1]?.run_id;
  let counted = 0;
  for (const run of rest) {
    placed.push({ run, before: cursor });
    counted += 1;
    if (counted === PAGE_LIMIT) {
      cursor = run.run_id;
      counted = 0;
    }
  }
  return placed;
}

/** One lane and its runs, lanes ordered by their newest run. */
function lanesOf(
  placed: readonly { run: WorkflowRun; before?: string }[],
): { name: string; runs: { run: WorkflowRun; before?: string }[] }[] {
  const byLane = new Map<string, { run: WorkflowRun; before?: string }[]>();
  for (const entry of placed) {
    const lane = byLane.get(entry.run.lane) ?? [];
    lane.push(entry);
    byLane.set(entry.run.lane, lane);
  }
  return [...byLane.entries()]
    .map(([name, laneRuns]) => ({
      name,
      runs: [...laneRuns].sort((a, b) => b.run.started_at.localeCompare(a.run.started_at)),
    }))
    .sort((a, b) => (b.runs[0]?.run.started_at ?? "").localeCompare(a.runs[0]?.run.started_at ?? ""));
}

/** One run: its name, state, sessions, tokens, last event and, for the owner, End run. */
function WorkflowRunRow({
  run,
  userId,
  before,
  owned,
  onEnded,
}: {
  run: WorkflowRun;
  userId: string;
  before?: string;
  owned: boolean;
  onEnded: () => void;
}) {
  const key = [...workflowKeys.runs(userId, run.workflow_id), "row", run.run_id];
  const detail = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowRuns(run.workflow_id, before, signal)
      .then((runs) => runs.find((row) => row.run_id === run.run_id) ?? null),
    initialData: run,
  });
  // An ended run drops its subscription; a reopen arrives as trace_folder and re-reads the list.
  useLiveSubjects(detail.data?.ended_at === null ? [liveSubject.traceRun(run.run_id)] : [], key);
  const shown = detail.data ?? run;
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
        {` · ${formatRelative(shown.last_event_at)}`}
      </span>
      {owned ? (
        <EndRun workflowId={run.workflow_id} lane={run.lane} name={run.name} onEnded={onEnded} />
      ) : null}
    </li>
  );
}

/** Close a run here. It does not stop the agent, and a session that keeps sending reopens it. */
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
        This closes the run here. It does not stop the agent, and a session that keeps sending opens it again.
      </span>
      <button type="button" className="button-secondary" disabled={busy} onClick={() => setConfirming(false)}>
        Cancel
      </button>
      <button type="button" className="button-danger" disabled={busy} onClick={() => void confirm()}>
        End run
      </button>
      {failed ? <span role="alert" className="text-[11px] text-err">Could not end this run.</span> : null}
    </span>
  );
}
