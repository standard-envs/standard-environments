"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import type { ReactNode } from "react";

import { LoopSettingsCard } from "@/components/loop-settings";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";
import {
  WorkflowLaneDeleteMenu,
  useWorkflowLaneDeletion,
  type WorkflowLaneDeletion,
} from "@/components/workflow-lane-delete";
import { WorkflowProxyLine } from "@/components/workflow-proxy-line";
import { Failure, useWorkflowRecords } from "@/components/workflow-refinement";
import { useRunPages } from "@/components/workflow-runs";
import type { WorkflowRecords } from "@/data/refinement-client";
import { repositoryForLane, workflowLinks, type TraceFolderDetail } from "@/data/traces-client";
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
      {(folder, userId, failed) => (
        <LanePageContent
          workflowId={workflowId}
          lane={lane}
          folder={folder}
          userId={userId}
          failed={failed}
        />
      )}
    </WorkflowFolder>
  );
}

/** Mounted lane header and body sharing deletion state so content actions disable while deleting. */
function LanePageContent({
  workflowId,
  lane,
  folder,
  userId,
  failed,
}: {
  readonly workflowId: string;
  readonly lane: string;
  readonly folder: TraceFolderDetail;
  readonly userId: string;
  readonly failed: ReactNode;
}) {
  const router = useRouter();
  const owned = folder.owner_id === userId;
  const serviceOn = Boolean(folder.refinement);
  const deletion = useWorkflowLaneDeletion(userId, workflowId, lane, () => {
    router.push(workflowHref(workflowId));
  });
  const deleting = deletion.deleting;
  const runProps = { workflowId, lane, userId, owned, disabled: deleting };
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
          owned={owned}
          serviceOn={serviceOn}
          deletion={deletion}
        />
        <WorkflowProxyLine owned={owned} />
      </header>
      <div className="space-y-3 p-4">
        {failed}
        <fieldset disabled={deleting} className="min-w-0 space-y-3 border-0 p-0">
          <LoopSettingsCard folder={folder} userId={userId} lane={lane} credentialMode="summary">
            {serviceOn ? (
              <RefinedLaneRuns {...runProps} linked={Boolean(repositoryForLane(workflowLinks(folder), lane))} />
            ) : (
              <LaneRunList {...runProps} linked={Boolean(repositoryForLane(workflowLinks(folder), lane))} records={null} readAt={0} />
            )}
          </LoopSettingsCard>
        </fieldset>
      </div>
    </div>
  );
}

/** Lane title row with the owner's Settings link and Delete lane menu; redirects to the workflow after delete. */
function LaneHeader({
  workflowId,
  lane,
  owned,
  serviceOn,
  deletion,
}: {
  readonly workflowId: string;
  readonly lane: string;
  readonly owned: boolean;
  readonly serviceOn: boolean;
  readonly deletion: WorkflowLaneDeletion;
}) {
  const deleting = deletion.deleting;
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <h1 className="min-w-0 break-words text-[15px] font-medium">{lane}</h1>
        {owned ? (
          <span className="ml-auto flex flex-wrap items-center gap-2">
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
  disabled,
}: {
  workflowId: string;
  lane: string;
  userId: string;
  owned: boolean;
  linked: boolean;
  disabled: boolean;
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
        readAt={records.readAt}
        disabled={disabled}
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
  readAt,
  disabled,
}: {
  workflowId: string;
  lane: string;
  userId: string;
  owned: boolean;
  linked: boolean;
  records: WorkflowRecords | null;
  /** When the records were last read, so a send that finds no record can be sent again. */
  readAt: number;
  disabled: boolean;
}) {
  const list = useRunPages(workflowId, userId, owned, lane, !disabled);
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
              readAt={readAt}
              owned={owned}
              userId={userId}
              linked={linked}
              disabled={disabled}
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
          disabled={disabled || list.isFetchingNextPage}
          onClick={() => void list.fetchNextPage()}
        >
          Show more
        </button>
      ) : null}
    </>
  );
}
