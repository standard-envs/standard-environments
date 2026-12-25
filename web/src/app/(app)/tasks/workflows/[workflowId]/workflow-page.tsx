"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { SECTION_FRAME, sectionClass } from "@/components/benchmark-sections";
import { WorkflowDownloadButton } from "@/components/workflow-download";
import { hideable, HideOffLanes, isOn, LaneHeading } from "@/components/workflow-lane-controls";
import { Failure, UNAVAILABLE, useWorkflowRecords, WorkflowRefinementLine } from "@/components/workflow-refinement";
import { lanesOf, useRunPages } from "@/components/workflow-runs";
import { DatasetRequestError } from "@/data/dataset-client";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import type { WorkflowRecords } from "@/data/refinement-client";
import { fetchTraceFolder, type TraceFolderDetail, traceKeys } from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { tasksSectionHref } from "../../tasks-sections";
import { workflowHref, workflowLogHref, workflowSettingsHref } from "../workflow-addresses";
import { CustomRefinements } from "./custom-refinements";
import { MasterPlan } from "./master-plan";
import { WorkflowEvents } from "./workflow-events";
import { WorkflowPageRun } from "./workflow-page-run";

/** A page of one workflow: *children* once its folder is read, or why there is no page. */
export function WorkflowFolder({ workflowId, children }: {
  workflowId: string;
  /** Given the folder, who reads it, and what to say when a later read of it failed. */
  children: (folder: TraceFolderDetail, userId: string, failed: ReactNode) => ReactNode;
}) {
  const { identity } = useIdentity();
  const key = traceKeys.folder(identity.userId, workflowId);
  const folder = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolder(workflowId, signal) });
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  useFollowPlugins(folder.data?.owner_id === identity.userId);
  const retry = () => void folder.refetch();
  // The app shell clips what overflows, so every state scrolls in here.
  const scroller = (page: ReactNode) => <div className="h-full overflow-y-auto">{page}</div>;
  // Gone, or not the reader's: the app answers both the same way.
  const missing = folder.error instanceof DatasetRequestError && folder.error.status === 404;
  if (missing) return scroller(<div className="p-6"><Failure text="This workflow was not found." /></div>);
  if (!folder.data) {
    return scroller(
      <div className="p-6">
        {folder.isError ? (
          <Failure text="Could not load this workflow." onRetry={retry} />
        ) : (
          <p role="status" className="font-mono text-[11px] text-faint">Loading workflow…</p>
        )}
      </div>,
    );
  }
  // Where refinement is not set up there is no page, and the service is never asked.
  if (!folder.data.refinement) return scroller(<div className="p-6"><Failure text="This page was not found." /></div>);
  const failed = folder.isError ? <Failure text="Could not load this workflow." onRetry={retry} /> : null;
  return scroller(children(folder.data, identity.userId, failed));
}

/** One workflow's page: its finished runs by lane with what the refinement service holds of each, or its event log. */
export function WorkflowPageView({ workflowId, log = false }: { workflowId: string; log?: boolean }) {
  return (
    <WorkflowFolder workflowId={workflowId}>
      {(folder, userId, failed) => (
        <div className="mx-auto w-full max-w-4xl">
          <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
            <Link className="button-secondary" href={tasksSectionHref("workflows")}>
              Workflows
            </Link>
            <h1 className="min-w-0 break-words text-[15px] font-medium">{folder.name}</h1>
            {folder.owner_id === userId ? (
              <WorkflowDownloadButton folder={folder}>
                <Link className="button-secondary" href={workflowSettingsHref(workflowId)}>
                  Settings
                </Link>
              </WorkflowDownloadButton>
            ) : null}
          </header>
          <div className="space-y-3 p-4">
            {failed}
            <nav aria-label="Workflow views" className={SECTION_FRAME}>
              <Link href={workflowHref(workflowId)} aria-current={log ? undefined : "page"} className={sectionClass(!log)}>
                Runs
              </Link>
              <Link href={workflowLogHref(workflowId)} aria-current={log ? "page" : undefined} className={sectionClass(log)}>
                Event log
              </Link>
            </nav>
            {log ? (
              <WorkflowEvents workflowId={workflowId} userId={userId} />
            ) : (
              <WorkflowLanes
                workflowId={workflowId}
                userId={userId}
                owned={folder.owner_id === userId}
                linked={Boolean(folder.refinement?.repository)}
              />
            )}
          </div>
        </div>
      )}
    </WorkflowFolder>
  );
}

/** The service's line about the workflow, then its lanes, each read on its own so one failing hides neither. */
function WorkflowLanes({ workflowId, userId, owned, linked }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  linked: boolean;
}) {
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
      <CustomRefinements workflowId={workflowId} userId={userId} owned={owned} linked={linked} />
      {/* Records the list card cached hold no runs or rounds, so no run's status is read from them. */}
      <Lanes
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        linked={linked}
        records={held?.runs && held.rounds ? held : null}
      />
    </>
  );
}

/** The finished runs by lane, newest first, a page at a time, and each lane the service knows besides. */
function Lanes({
  workflowId,
  userId,
  owned,
  linked,
  records,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  linked: boolean;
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
  const loaded = list.data.pages.flatMap((page) => page.runs);
  const ended = loaded.filter((run) => run.ended_at !== null);
  // A lane's row and its hiding read the runs still going too, as on the list.
  const every = new Map(lanesOf(loaded).map((lane) => [lane.name, lane.runs]));
  const grouped = lanesOf(ended);
  const ran = new Set(grouped.map((lane) => lane.name));
  // A lane the service knows with no finished run loaded is listed after the rest, as on the list.
  const lanes = [
    ...grouped,
    ...(records?.lanes ?? []).filter((lane) => !ran.has(lane.name)).map((lane) => ({ name: lane.name, runs: [] })),
  ];
  const anyOff = owned && records !== null && lanes.some((lane) => !isOn(records, lane.name));
  const hideOff = owned && (records?.workflow?.hideOff ?? false);
  const shown = hideOff && records
    ? lanes.filter((lane) => !hideable({ name: lane.name, runs: every.get(lane.name) ?? [] }, records))
    : lanes;
  return (
    <>
      {list.isError ? <Failure text="Could not refresh this workflow's runs." onRetry={retry} /> : null}
      {records?.workflow?.group ? (
        <MasterPlan
          workflowId={workflowId}
          userId={userId}
          workflow={records.workflow}
          group={records.workflow.group}
          lanes={records.lanes}
          rounds={records.rounds ?? []}
          runs={ended}
          linked={linked}
        />
      ) : null}
      {hideOff || anyOff ? <HideOffLanes workflowId={workflowId} userId={userId} hideOff={hideOff} /> : null}
      {shown.map(({ name, runs }) => (
        <section key={name} aria-label={`${name} lane`} className="surface-card overflow-hidden">
          <div className="flex items-start gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
            <div className="min-w-0 flex-1">
              {records ? (
                // The list's own row, its h4 name and all: one component on both pages.
                <LaneHeading workflowId={workflowId} userId={userId} name={name} runs={every.get(name) ?? []} records={records} owned={owned} linked={linked} />
              ) : (
                <h2 className="min-w-0 break-words font-mono text-[11.5px] font-medium">{name}</h2>
              )}
            </div>
            {owned ? (
              <Link className="button-secondary -mt-1" href={workflowSettingsHref(workflowId, name)} aria-label={`${name} settings`}>
                Settings
              </Link>
            ) : null}
          </div>
          {runs.length > 0 ? (
            <ul className="divide-y divide-border-soft px-4">
              {runs.map((run) => (
                <WorkflowPageRun key={run.run_id} run={run} records={records} owned={owned} userId={userId} linked={linked} />
              ))}
            </ul>
          ) : null}
        </section>
      ))}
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
