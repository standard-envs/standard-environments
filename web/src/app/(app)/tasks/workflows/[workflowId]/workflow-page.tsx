"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { counted, UNAVAILABLE, useWorkflowRecords, WorkflowRefinementLine } from "@/components/workflow-refinement";
import { lanesOf, useRunPages } from "@/components/workflow-runs";
import { DatasetRequestError } from "@/data/dataset-client";
import type { WorkflowRecords } from "@/data/refinement-client";
import { fetchTraceFolder, traceKeys } from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { WorkflowPageRun } from "./workflow-page-run";

/** A failure in the error color, with Retry where reading again can help. */
function Failure({ text, onRetry }: { text: string; onRetry?: () => void }) {
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
      {text}
      {onRetry ? (
        <button type="button" className="button-secondary" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </p>
  );
}

/** One workflow's page: its finished runs by lane, with what the refinement service holds of each. */
export function WorkflowPageView({ workflowId }: { workflowId: string }) {
  const { identity } = useIdentity();
  const key = traceKeys.folder(identity.userId, workflowId);
  const folder = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolder(workflowId, signal) });
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  const retry = () => void folder.refetch();
  // Gone, or not the reader's: the app answers both the same way.
  const missing = folder.error instanceof DatasetRequestError && folder.error.status === 404;
  if (missing) return <div className="p-6"><Failure text="This workflow was not found." /></div>;
  if (!folder.data) {
    return (
      <div className="p-6">
        {folder.isError ? (
          <Failure text="Could not load this workflow." onRetry={retry} />
        ) : (
          <p role="status" className="font-mono text-[11px] text-faint">Loading workflow…</p>
        )}
      </div>
    );
  }
  // Where refinement is not set up there is no page, and the service is never asked.
  if (!folder.data.refinement) return <div className="p-6"><Failure text="This page was not found." /></div>;
  return (
    <div className="mx-auto w-full max-w-4xl">
      <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
        <Link className="button-secondary" href="/tasks?section=workflows">
          Workflows
        </Link>
        <h1 className="min-w-0 break-words text-[15px] font-medium">{folder.data.name}</h1>
      </header>
      <div className="space-y-3 p-4">
        {folder.isError ? <Failure text="Could not load this workflow." onRetry={retry} /> : null}
        <WorkflowLanes workflowId={workflowId} userId={identity.userId} owned={folder.data.owner_id === identity.userId} />
      </div>
    </div>
  );
}

/** The service's line about the workflow, then its lanes, each read on its own so one failing hides neither. */
function WorkflowLanes({ workflowId, userId, owned }: { workflowId: string; userId: string; owned: boolean }) {
  const records = useWorkflowRecords(workflowId, userId);
  const held = records.data;
  const retry = () => void records.refetch();
  return (
    <>
      {held ? (
        <WorkflowRefinementLine refinement={{ records: held, stale: records.isError, retry }} />
      ) : records.isError ? (
        <Failure text={UNAVAILABLE} onRetry={retry} />
      ) : null}
      {/* Records the list card cached hold no runs or rounds, so no run's status is read from them. */}
      <Lanes workflowId={workflowId} userId={userId} owned={owned} records={held?.runs && held.rounds ? held : null} />
    </>
  );
}

/** The finished runs by lane, newest first, a page at a time, and each lane the service knows besides. */
function Lanes({
  workflowId,
  userId,
  owned,
  records,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  records: WorkflowRecords | null;
}) {
  const list = useRunPages(workflowId, userId, owned);
  const retry = () => void list.refetch();
  if (!list.data) {
    return list.isError ? (
      <Failure text="Could not load this workflow's runs." onRetry={retry} />
    ) : (
      <p className="font-mono text-[11px] text-faint">Loading runs…</p>
    );
  }
  const ended = list.data.pages.flatMap((page) => page.runs).filter((run) => run.ended_at !== null);
  const grouped = lanesOf(ended);
  const ran = new Set(grouped.map((lane) => lane.name));
  // A lane the service knows with no finished run loaded is listed after the rest, as on the list.
  const lanes = [
    ...grouped,
    ...(records?.lanes ?? []).filter((lane) => !ran.has(lane.name)).map((lane) => ({ name: lane.name, runs: [] })),
  ];
  return (
    <>
      {list.isError ? <Failure text="Could not refresh this workflow's runs." onRetry={retry} /> : null}
      {lanes.map(({ name, runs }) => {
        const record = records?.lanes.find((each) => each.name === name);
        return (
          <section key={name} aria-label={`${name} lane`} className="surface-card overflow-hidden">
            <div className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
              <h2 className="min-w-0 break-words font-mono text-[11.5px] font-medium">{name}</h2>
              {record ? (
                <span className="font-mono text-[10.5px] text-faint">
                  {counted(record.runs, "run")} · {record.open} not refined yet
                </span>
              ) : null}
            </div>
            {runs.length > 0 ? (
              <ul className="divide-y divide-border-soft px-4">
                {runs.map((run) => <WorkflowPageRun key={run.run_id} run={run} records={records} />)}
              </ul>
            ) : null}
          </section>
        );
      })}
      {/* Said only once every page is read: an older run may have ended. */}
      {ended.length === 0 && !list.hasNextPage && !list.isError ? (
        <p className="font-mono text-[11px] text-faint">No finished runs yet.</p>
      ) : null}
      {list.hasNextPage ? (
        <button type="button" className="button-secondary" disabled={list.isFetchingNextPage} onClick={() => void list.fetchNextPage()}>
          Show more
        </button>
      ) : null}
    </>
  );
}
