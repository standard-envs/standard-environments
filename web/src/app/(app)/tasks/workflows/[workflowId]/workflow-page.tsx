"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { TraceGroupRow } from "@/components/agent-traces";
import { SECTION_FRAME, sectionClass } from "@/components/benchmark-sections";
import { LoopSettingsCard } from "@/components/loop-settings";
import { useWorkflowLanes } from "@/components/use-workflow-lanes";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { WorkflowDownloadButton } from "@/components/workflow-download";
import { hideable, HideOffLanes, isOn } from "@/components/workflow-lane-controls";
import { WorkflowLaneRow } from "@/components/workflow-lane-row";
import { WorkflowProxyLine } from "@/components/workflow-proxy-line";
import { Failure, useWorkflowRecords, WorkflowRefinementLine } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import type { WorkflowRecords } from "@/data/refinement-client";
import { fetchTraceFolder, repositoryForLane, type TraceFolderDetail, type TraceGroup, traceKeys } from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { keyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

import { tasksSectionHref } from "../../tasks-sections";
import { workflowHref, workflowLogHref, workflowSettingsHref } from "../workflow-addresses";
import { CustomRefinements } from "./custom-refinements";
import { MasterPlan } from "./master-plan";
import { WorkflowEvents } from "./workflow-events";
import { WorkflowTracker } from "./workflow-tracker";

/** A page of one workflow: *children* once its folder is read, or why there is no page. */
export function WorkflowFolder({ workflowId, requireRefinement = true, children }: {
  workflowId: string;
  /** When true (default), answers not found if the refinement service is not configured. */
  requireRefinement?: boolean;
  /** Given the folder, who reads it, and what to say when a later read of it failed. */
  children: (folder: TraceFolderDetail, userId: string, failed: ReactNode) => ReactNode;
}) {
  const { identity } = useIdentity();
  useObserveQueryRefusals();
  const client = useQueryClient();
  const key = traceKeys.folder(identity.userId, workflowId);
  const refused = keyRefusal(client, key);
  const folder = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchTraceFolder(workflowId, signal),
    // A successful read lifts a refusal even when it repeats a local cache update.
    notifyOnChangeProps: refused ? "all" : undefined,
  });
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  const data = refused ? undefined : folder.data;
  useFollowPlugins(data?.owner_id === identity.userId);
  const retry = () => void folder.refetch();
  // The app shell clips what overflows, so every state scrolls in here.
  const scroller = (page: ReactNode) => <div className="h-full overflow-y-auto">{page}</div>;
  // Gone, or not the reader's: the app answers both the same way.
  const error = folder.error ?? refused;
  const status = error instanceof DatasetRequestError ? error.status : undefined;
  if (status === 404) return scroller(<div className="p-6"><Failure text="This workflow was not found." /></div>);
  if (status === 401 || status === 403) {
    return scroller(<div className="p-6"><Failure text="You don't have access to this workflow." /></div>);
  }
  if (!data) {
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
  if (requireRefinement && !data.refinement) return scroller(<div className="p-6"><Failure text="This page was not found." /></div>);
  const failed = folder.isError ? <Failure text="Could not load this workflow." onRetry={retry} /> : null;
  return scroller(children(data, identity.userId, failed));
}

/** Level 2: one workflow's lanes and uploaded trace groups, or with `?view=log` its event log. */
export function WorkflowPageView({ workflowId, log = false }: { workflowId: string; log?: boolean }) {
  return (
    <WorkflowFolder workflowId={workflowId} requireRefinement={log}>
      {(folder, userId, failed) => {
        const owned = folder.owner_id === userId;
        const serviceOn = Boolean(folder.refinement);
        return (
          <div className="mx-auto w-full max-w-4xl">
            <header className="space-y-1.5 border-b border-border px-4 py-3">
              <WorkflowCrumbs
                items={
                  log
                    ? [
                        { label: "Workflows", href: tasksSectionHref("workflows") },
                        { label: folder.name, href: workflowHref(workflowId) },
                      ]
                    : [{ label: "Workflows", href: tasksSectionHref("workflows") }]
                }
              />
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="min-w-0 break-words text-[15px] font-medium">
                  {log ? "Event log" : folder.name}
                </h1>
                {!log && owned ? (
                  <WorkflowDownloadButton folder={folder}>
                    {serviceOn ? (
                      <Link className="button-secondary" href={workflowSettingsHref(workflowId)}>
                        Settings
                      </Link>
                    ) : null}
                  </WorkflowDownloadButton>
                ) : null}
              </div>
              {!log ? <WorkflowProxyLine owned={owned} /> : null}
            </header>
            <div className="space-y-3 p-4">
              {failed}
              {serviceOn ? (
                <nav aria-label="Workflow views" className={SECTION_FRAME}>
                  <Link href={workflowHref(workflowId)} aria-current={log ? undefined : "page"} className={sectionClass(!log)}>
                    Runs
                  </Link>
                  <Link href={workflowLogHref(workflowId)} aria-current={log ? "page" : undefined} className={sectionClass(log)}>
                    Event log
                  </Link>
                </nav>
              ) : null}
              {/* Review note: the Event log takes precedence. Runs shows Loop settings and stored lanes even when refinement is off. */}
              {log ? (
                <WorkflowEvents workflowId={workflowId} userId={userId} />
              ) : (
                <>
                  <LoopSettingsCard folder={folder} userId={userId} credentialMode="summary" />
                  {serviceOn ? (
                    <RefinedLanes
                      key={JSON.stringify([userId, workflowId])}
                      workflowId={workflowId}
                      userId={userId}
                      owned={owned}
                      refinement={folder.refinement}
                      groups={folder.groups}
                    />
                  ) : (
                    <LaneList
                      workflowId={workflowId}
                      userId={userId}
                      owned={owned}
                      refinement={null}
                      serviceOn={false}
                      records={null}
                      groups={folder.groups}
                    />
                  )}
                </>
              )}
            </div>
          </div>
        );
      }}
    </WorkflowFolder>
  );
}

/** The service's line about the workflow, then its lanes, each read on its own so one failing hides neither. */
function RefinedLanes({ workflowId, userId, owned, refinement, groups }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  refinement: TraceFolderDetail["refinement"];
  groups: readonly TraceGroup[];
}) {
  const records = useWorkflowRecords(workflowId, userId);
  const held = records.data;
  const retry = () => void records.refetch();
  return (
    <>
      {held ? (
        <WorkflowRefinementLine refinement={{ records: held, stale: records.isError, retry }} />
      ) : records.isError ? (
        <Failure text={records.failureText} onRetry={retry} />
      ) : null}
      <CustomRefinements workflowId={workflowId} userId={userId} owned={owned} refinement={refinement} />
      {held ? (
        <WorkflowTracker
          workflowId={workflowId}
          userId={userId}
          owned={owned}
          records={held}
        />
      ) : null}
      {/* Records the list card cached hold no runs or rounds, so no lane's full status is read from them. */}
      <LaneList
        workflowId={workflowId}
        userId={userId}
        owned={owned}
        refinement={refinement}
        serviceOn
        records={held?.runs && held.rounds ? held : null}
        groups={groups}
      />
    </>
  );
}

/** Every lane of a workflow newest activity first, plus any service-only lanes and uploaded groups. */
function LaneList({
  workflowId,
  userId,
  owned,
  refinement,
  serviceOn,
  records,
  groups,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  refinement: TraceFolderDetail["refinement"];
  serviceOn: boolean;
  records: WorkflowRecords | null;
  groups: readonly TraceGroup[];
}) {
  const query = useWorkflowLanes(workflowId, userId);
  const retry = () => void query.refetch();
  if (!query.data) {
    return (
      <>
        {query.isError ? (
          <Failure text="Could not load this workflow's lanes." onRetry={retry} />
        ) : (
          <p className="font-mono text-[11px] text-faint">Loading lanes…</p>
        )}
        <UploadedGroups groups={groups} />
      </>
    );
  }
  const byName = new Map(query.data.map((lane) => [lane.name, lane]));
  // A lane the service knows with no app run yet is listed after the rest.
  const entries = [
    ...query.data.map((lane) => ({ name: lane.name, lane })),
    ...(records?.lanes ?? [])
      .filter((lane) => !byName.has(lane.name))
      .map((lane) => ({ name: lane.name, lane: undefined })),
  ];
  const anyOff = owned && records !== null && entries.some((entry) => !isOn(records, entry.name));
  const hideOff = owned && (records?.workflow?.hideOff ?? false);
  const shown =
    hideOff && records
      ? entries.filter(
          (entry) =>
            !hideable(
              {
                name: entry.name,
                runs: entry.lane ? [entry.lane.newest] : [],
                hasOpenRun: entry.lane?.has_open_run,
              },
              records,
            ),
        )
      : entries;
  return (
    <>
      {query.isError ? (
        <Failure text="Could not refresh this workflow's lanes." onRetry={retry} />
      ) : null}
      {/* Review note: _with_run_names supplies known names for older sources, so MasterPlan needs only the newest run per lane. */}
      {records?.workflow?.group ? (
        <MasterPlan
          workflowId={workflowId}
          userId={userId}
          workflow={records.workflow}
          group={records.workflow.group}
          lanes={records.lanes}
          rounds={records.rounds ?? []}
          runs={query.data.map((lane) => lane.newest)}
          linked={Boolean(refinement?.repository)}
        />
      ) : null}
      {hideOff || anyOff ? (
        <HideOffLanes workflowId={workflowId} userId={userId} hideOff={hideOff} />
      ) : null}
      {shown.length > 0 ? (
        <ul className="space-y-2">
          {shown.map(({ name, lane }) => (
            <WorkflowLaneRow
              key={name}
              workflowId={workflowId}
              userId={userId}
              name={name}
              lane={lane}
              records={records}
              owned={owned}
              linked={Boolean(repositoryForLane(refinement, name))}
              serviceOn={serviceOn}
            />
          ))}
        </ul>
      ) : entries.length > 0 ? (
        <p className="font-mono text-[11px] text-faint">
          Every lane is off: untick Hide to see them.
        </p>
      ) : !query.isError ? (
        <p className="font-mono text-[11px] text-faint">No runs yet.</p>
      ) : null}
      <UploadedGroups groups={groups} />
    </>
  );
}

/** Uploaded trace groups at the foot of level 2, omitted when the workflow has none. */
function UploadedGroups({ groups }: { groups: readonly TraceGroup[] }) {
  if (groups.length === 0) return null;
  return (
    <section aria-label="Uploaded traces" className="surface-card overflow-hidden">
      <div className="border-b border-border-soft bg-elev/65 px-4 py-2">
        <h2 className="section-label">Uploaded traces</h2>
      </div>
      <ul className="divide-y divide-border-soft px-4 py-2">
        {groups.map((group) => (
          <TraceGroupRow key={group.group_id} group={group} />
        ))}
      </ul>
    </section>
  );
}
