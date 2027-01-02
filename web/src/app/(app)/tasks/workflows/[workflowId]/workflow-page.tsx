"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { TraceGroupRow } from "@/components/agent-traces";
import { SECTION_FRAME, sectionClass } from "@/components/benchmark-sections";
import { LoopSettingsCard } from "@/components/loop-settings";
import { useWorkflowLanes } from "@/components/use-workflow-lanes";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { WorkflowExportMenu } from "@/components/workflow-download";
import { hideable, HideOffLanes, isOn } from "@/components/workflow-lane-controls";
import { LaneLegend, WorkflowLaneRow } from "@/components/workflow-lane-row";
import { WorkflowProxyLine } from "@/components/workflow-proxy-line";
import { Failure, useSwitchedOn, useWorkflowRecords, WorkflowRefinementLine } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import {
  fetchStagedSettings,
  refinementKeys,
  type StagedSetting,
  type WorkflowRecords,
} from "@/data/refinement-client";
import {
  fetchTraceFolder,
  repositoryForLane,
  workflowLinks,
  type TraceFolderDetail,
  type TraceGroup,
  traceKeys,
} from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useDocumentTitle } from "@/lib/page-title";
import { keyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

import { tasksSectionHref } from "../../tasks-sections";
import { canonicalUuid, workflowHref, workflowLogHref, workflowRefineHref, workflowSettingsHref } from "../workflow-addresses";
import { CustomRefinements } from "./custom-refinements";
import { WorkflowEvents } from "./workflow-events";
import { orderWorkflowLanes } from "./workflow-lane-order";
import { WorkflowTracker } from "./workflow-tracker";

/** Owner's header link to the custom refinement form when workflow refinement starts are switched on. */
function StartRefinementLink({ workflowId }: { workflowId: string }) {
  if (useSwitchedOn("workflow-refinement", true) !== true) return null;
  return (
    <Link className="button-secondary" href={workflowRefineHref(workflowId)}>
      Start a refinement
    </Link>
  );
}

/** A page of one workflow: *children* once its folder is read, or why there is no page. */
export function WorkflowFolder({ workflowId, requireRefinement = true, fallbackTitle, titleSuffix, children }: {
  workflowId: string;
  /** When true (default), answers not found if the refinement service is not configured. */
  requireRefinement?: boolean;
  /** Fallback browser tab title while the folder loads or fails to load. */
  fallbackTitle?: string;
  /** Optional suffix appended to the loaded folder name in the browser tab title. */
  titleSuffix?: string;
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
  const syncTitle = fallbackTitle !== undefined || titleSuffix !== undefined;
  useDocumentTitle(
    syncTitle && data?.name ? (titleSuffix ? `${data.name} — ${titleSuffix}` : data.name) : undefined,
    syncTitle ? fallbackTitle : undefined,
  );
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
          <p role="status" className="text-xs text-faint">Loading workflow…</p>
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
  const canonicalId = canonicalUuid(workflowId);
  return (
    <WorkflowFolder
      workflowId={canonicalId}
      requireRefinement={log}
      fallbackTitle={log ? "Workflow log" : "Workflow"}
      titleSuffix={log ? "Event log" : undefined}
    >
      {(folder, userId, failed) => {
        const id = folder.folder_id;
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
                        { label: folder.name, href: workflowHref(id) },
                      ]
                    : [{ label: "Workflows", href: tasksSectionHref("workflows") }]
                }
              />
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="min-w-0 break-words text-[15px] font-medium">
                  {log ? "Event log" : folder.name}
                </h1>
                {!log && owned ? (
                  <WorkflowExportMenu folder={folder}>
                    {serviceOn ? <StartRefinementLink workflowId={id} /> : null}
                    <Link className="button-secondary" href={workflowSettingsHref(id)}>
                      Settings
                    </Link>
                  </WorkflowExportMenu>
                ) : null}
              </div>
              {!log ? <WorkflowProxyLine owned={owned} /> : null}
            </header>
            <div className="space-y-3 p-4">
              {failed}
              {serviceOn ? (
                <nav aria-label="Workflow views" className={SECTION_FRAME}>
                  <Link href={workflowHref(id)} aria-current={log ? undefined : "page"} className={sectionClass(!log)}>
                    Runs
                  </Link>
                  <Link href={workflowLogHref(id)} aria-current={log ? "page" : undefined} className={sectionClass(log)}>
                    Event log
                  </Link>
                </nav>
              ) : null}
              {/* Review note: the Event log takes precedence. Runs shows Loop settings and stored lanes even when refinement is off. */}
              {log ? (
                <WorkflowEvents workflowId={id} userId={userId} />
              ) : (
                <>
                  <LoopSettingsCard folder={folder} userId={userId} credentialMode="summary" />
                  {serviceOn ? (
                    <RefinedLanes
                      key={JSON.stringify([userId, id])}
                      workflowId={id}
                      userId={userId}
                      owned={owned}
                      refinement={folder.refinement}
                      groups={folder.groups}
                    />
                  ) : (
                    <UnrefinedLanes
                      workflowId={id}
                      userId={userId}
                      owned={owned}
                      links={workflowLinks(folder)}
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
  const lanesQuery = useWorkflowLanes(workflowId, userId);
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
          runs={lanesQuery.data?.map((lane) => lane.newest) ?? []}
          refinement={refinement}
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
        query={lanesQuery}
        groups={groups}
      />
    </>
  );
}

/** Stored lanes when refinement is switched off, reading app lanes plus owner-staged grouping once. */
function UnrefinedLanes({ workflowId, userId, owned, links, groups }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  links: TraceFolderDetail["refinement"];
  groups: readonly TraceGroup[];
}) {
  const query = useWorkflowLanes(workflowId, userId);
  const stagedKey = refinementKeys.stagedSettingsAll(userId, workflowId);
  const staged = useQuery({
    queryKey: stagedKey,
    queryFn: ({ signal }) => fetchStagedSettings(workflowId, { allLanes: true, signal }),
    enabled: owned,
    refetchOnMount: "always",
  });
  useLiveSubjects([owned && liveSubject.refinement(workflowId)], refinementKeys.stagedSettings(userId, workflowId));
  return (
    <LaneList
      workflowId={workflowId}
      userId={userId}
      owned={owned}
      refinement={links}
      serviceOn={false}
      records={null}
      stagedSettings={owned && !staged.isError ? staged.data : undefined}
      query={query}
      groups={groups}
    />
  );
}

/** Resolve each lane's effective staged grouping (lane override > workflow staged > `"off"`). */
function stagedGroupingFor(stagedSettings: readonly StagedSetting[] | undefined, lane: string): string {
  const laneRow = stagedSettings?.find((row) => row.lane === lane && row.name === "group");
  if (laneRow) return laneRow.value;
  const wfRow = stagedSettings?.find((row) => row.lane === "" && row.name === "group");
  return wfRow?.value ?? "off";
}

/** Every lane of a workflow newest activity first, plus any service-only lanes and uploaded groups. */
function LaneList({
  workflowId,
  userId,
  owned,
  refinement,
  serviceOn,
  records,
  stagedSettings,
  query,
  groups,
}: {
  workflowId: string;
  userId: string;
  owned: boolean;
  refinement: TraceFolderDetail["refinement"];
  serviceOn: boolean;
  records: WorkflowRecords | null;
  stagedSettings?: readonly StagedSetting[];
  query: ReturnType<typeof useWorkflowLanes>;
  groups: readonly TraceGroup[];
}) {
  const retry = () => void query.refetch();
  if (!query.data) {
    return (
      <>
        {query.isError ? (
          <Failure text="Could not load this workflow's lanes." onRetry={retry} />
        ) : (
          <p className="text-xs text-faint">Loading lanes…</p>
        )}
        <UploadedGroups groups={groups} />
      </>
    );
  }
  const entries = orderWorkflowLanes(workflowId, query.data, records);
  const anyOff = owned && records !== null && entries.some((entry) => !isOn(records, entry.name));
  const hideOff = owned && (records?.workflow?.hideOff ?? false);
  const hidden = new Set(records ? entries.filter((entry) => hideable({
    name: entry.name,
    runs: entry.lane ? [entry.lane.newest] : [],
    hasOpenRun: entry.lane?.has_open_run,
  }, records)).map((entry) => entry.name) : []);
  const shown = hideOff ? entries.filter((entry) => !hidden.has(entry.name)) : entries;
  return (
    <>
      {query.isError ? (
        <Failure text="Could not refresh this workflow's lanes." onRetry={retry} />
      ) : null}
      {hideOff || anyOff ? (
        <HideOffLanes workflowId={workflowId} userId={userId} hideOff={hideOff} count={hidden.size} />
      ) : null}
      {shown.length > 0 ? <LaneLegend /> : null}
      {shown.length > 0 ? (
        <ul className="divide-y divide-border-soft">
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
              stagedGrouping={!serviceOn && owned && stagedSettings !== undefined ? stagedGroupingFor(stagedSettings, name) : undefined}
            />
          ))}
        </ul>
      ) : entries.length > 0 ? (
        <p className="text-xs text-faint">
          Every lane is off: untick Hide to see them.
        </p>
      ) : !query.isError ? (
        <p className="text-xs text-faint">No runs yet.</p>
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
