"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";

import { LoopSettingsCard } from "@/components/loop-settings";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import { WorkflowLaneDeleteMenu, useWorkflowLaneDeletion } from "@/components/workflow-lane-delete";
import { WorkflowProxyLine } from "@/components/workflow-proxy-line";
import { Failure, useWorkflowRecords } from "@/components/workflow-refinement";
import { useRunPages } from "@/components/workflow-runs";
import type { WorkflowRecords } from "@/data/refinement-client";
import { repositoryForLane } from "@/data/traces-client";
import { cn } from "@/lib/utils";

import { tasksSectionHref } from "../../../../tasks-sections";
import { workflowHref, workflowSettingsHref } from "../../../workflow-addresses";
import { WorkflowFolder } from "../../workflow-page";
import { WorkflowPageRun } from "../../workflow-page-run";

/** Level 3: one lane's runs ordered newest first, with refinement status when the service is on. */
export function WorkflowLaneView({
  workflowId,
  lane,
}: {
  readonly workflowId: string;
  readonly lane: string;
}) {
  return (
    <WorkflowFolder workflowId={workflowId} requireRefinement={false}>
      {(folder, userId, failed) => {
        const owned = folder.owner_id === userId;
        const serviceOn = Boolean(folder.refinement);
        const runProps = { workflowId, lane, userId, owned };
        return (
          <div className="mx-auto w-full max-w-4xl">
            <header className="space-y-1.5 border-b border-border px-4 py-3">
              <WorkflowCrumbs
                items={[
                  { label: "Workflows", href: tasksSectionHref("workflows") },
                  { label: folder.name, href: workflowHref(workflowId) },
                ]}
              />
              <LaneHeader
                workflowId={workflowId}
                lane={lane}
                userId={userId}
                owned={owned}
                serviceOn={serviceOn}
              />
              <WorkflowProxyLine owned={owned} />
            </header>
            <div className="space-y-3 p-4">
              {failed}
              <LoopSettingsCard folder={folder} userId={userId} lane={lane} credentialMode="summary">
                {serviceOn ? (
                  <RefinedLaneRuns {...runProps} linked={Boolean(repositoryForLane(folder.refinement, lane))} />
                ) : (
                  <LaneRunList {...runProps} linked={false} records={null} />
                )}
              </LoopSettingsCard>
            </div>
          </div>
        );
      }}
    </WorkflowFolder>
  );
}

/** Lane title row with the owner's Settings link and Delete lane menu; redirects to the workflow after delete. */
function LaneHeader({
  workflowId,
  lane,
  userId,
  owned,
  serviceOn,
}: {
  readonly workflowId: string;
  readonly lane: string;
  readonly userId: string;
  readonly owned: boolean;
  readonly serviceOn: boolean;
}) {
  const router = useRouter();
  const deletion = useWorkflowLaneDeletion(userId, workflowId, lane, () => {
    router.push(workflowHref(workflowId));
  });
  const deleting = deletion.deleting;
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <h1 className="min-w-0 break-words text-[15px] font-medium">{lane}</h1>
        {owned ? (
          <span className="ml-auto flex flex-wrap items-center gap-2">
            {serviceOn ? (
              <Link
                className={cn("button-secondary", deleting && "pointer-events-none opacity-40")}
                href={workflowSettingsHref(workflowId, lane)}
                aria-disabled={deleting || undefined}
                tabIndex={deleting ? -1 : undefined}
                onClick={(event) => {
                  if (deleting) event.preventDefault();
                }}
              >
                Settings
              </Link>
            ) : null}
            <WorkflowLaneDeleteMenu deletion={deletion} name={lane} serviceOn={serviceOn} part="menu" />
          </span>
        ) : null}
      </div>
      {owned ? (
        <WorkflowLaneDeleteMenu deletion={deletion} name={lane} serviceOn={serviceOn} part="feedback" />
      ) : null}
    </div>
  );
}

/** Reads workflow refinement records for level 3 when the service is configured. */
function RefinedLaneRuns({
  workflowId,
  lane,
  userId,
  owned,
  linked,
}: {
  workflowId: string;
  lane: string;
  userId: string;
  owned: boolean;
  linked: boolean;
}) {
  const records = useWorkflowRecords(workflowId, userId);
  const held = records.data;
  const retry = () => void records.refetch();
  return (
    <>
      {records.isError ? <Failure text={records.failureText} onRetry={retry} /> : null}
      <LaneRunList
        workflowId={workflowId}
        lane={lane}
        userId={userId}
        owned={owned}
        linked={linked}
        records={held?.runs && held.rounds ? held : null}
      />
    </>
  );
}

/** Paged runs for one lane, re-read on `trace_folder` and, when owned, `gateway_calls`. */
function LaneRunList({
  workflowId,
  lane,
  userId,
  owned,
  linked,
  records,
}: {
  workflowId: string;
  lane: string;
  userId: string;
  owned: boolean;
  linked: boolean;
  records: WorkflowRecords | null;
}) {
  const list = useRunPages(workflowId, userId, owned, lane);
  const retry = () => void list.refetch();
  if (!list.data) {
    return list.isError ? (
      <Failure text="Could not load this lane's runs." onRetry={retry} />
    ) : (
      <p className="font-mono text-[11px] text-faint">Loading runs…</p>
    );
  }
  const runs = list.data.pages.flatMap((page) => page.runs);
  return (
    <>
      {list.isError ? (
        <Failure text="Could not refresh this lane's runs." onRetry={retry} />
      ) : null}
      {runs.length > 0 ? (
        <ul className="surface-card divide-y divide-border-soft px-4">
          {runs.map((run) => (
            <WorkflowPageRun
              key={run.run_id}
              run={run}
              records={records}
              owned={owned}
              userId={userId}
              linked={linked}
            />
          ))}
        </ul>
      ) : !list.hasNextPage && !list.isError ? (
        <p className="font-mono text-[11px] text-faint">No runs in this lane yet.</p>
      ) : null}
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
    </>
  );
}
