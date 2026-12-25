"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { Fragment } from "react";

import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { Chip } from "@/components/ui/chip";
import { WorkflowCredentialField } from "@/components/workflow-credential-field";
import { WorkflowDatabase } from "@/components/workflow-database";
import { WorkflowRepository } from "@/components/workflow-repository";
import { SettingRow, type SettingPlace } from "@/components/workflow-setting-field";
import { fetchRefinementSettings, refinementKeys } from "@/data/refinement-client";
import type { TraceFolderDetail } from "@/data/traces-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { SITE_NAME } from "@/lib/site";

import { tasksSectionHref } from "../../../tasks-sections";
import { workflowHref, workflowSettingsHref } from "../../workflow-addresses";
import { WorkflowFolder } from "../workflow-page";

/** Whether a setting is drawn elsewhere: the repository by its own row, the rest by the list of workflows. */
function drawnElsewhere(name: string, lane: string | undefined): boolean {
  return name === "target" || name === "hide_off" || (name === "group" && lane !== undefined);
}

/** The loop settings of a workflow, or of *lane*. */
export function WorkflowSettingsView({ workflowId, lane }: { workflowId: string; lane?: string }) {
  return (
    <WorkflowFolder workflowId={workflowId}>
      {(folder, userId, failed) => <LoopSettings folder={folder} userId={userId} lane={lane} failed={failed} />}
    </WorkflowFolder>
  );
}

/** The repository's row, then each setting the service describes, in its order. */
function LoopSettings({ folder, userId, lane, failed }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
  failed: React.ReactNode;
}) {
  const workflowId = folder.folder_id;
  const key = refinementKeys.settings(userId, workflowId);
  const settings = useQuery({
    queryKey: [...key, lane ?? ""],
    queryFn: ({ signal }) => fetchRefinementSettings(workflowId, lane, signal),
  });
  useLiveSubjects([liveSubject.refinement(workflowId)], key);
  const place: SettingPlace = { workflowId, userId, workflowName: folder.name, lane, owned: folder.owner_id === userId };
  const rows = (lane ? settings.data?.lane : settings.data?.workflow) ?? [];
  const heading = lane ? `Loop settings · ${lane}` : "Loop settings";
  return (
    <div className="mx-auto w-full max-w-4xl">
      <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
        <Link className="button-secondary" href={tasksSectionHref("workflows")}>
          Workflows
        </Link>
        <h1 className="min-w-0 break-words text-[15px] font-medium">
          <Link href={workflowHref(workflowId)}>{folder.name}</Link>
        </h1>
        {lane ? (
          <Link className="button-secondary ml-auto" href={workflowSettingsHref(workflowId)}>
            Workflow&apos;s settings
          </Link>
        ) : null}
      </header>
      <div className="space-y-3 p-4">
        {failed}
        <section aria-label={heading} className="surface-card">
          <h2 className="min-w-0 break-words rounded-t-[inherit] border-b border-border-soft bg-elev/65 px-4 py-2.5 font-mono text-[11.5px] font-medium">
            {heading}
          </h2>
          <div className="px-4 py-3">
            <div className="flex flex-wrap items-baseline gap-2">
              <WorkflowRepository
                workflowId={workflowId}
                userId={userId}
                repository={folder.refinement?.repository ?? null}
                owned={place.owned && !lane}
              />
              {lane ? <Chip>Workflow&apos;s</Chip> : null}
            </div>
            {settings.isError ? <Failure text={UNAVAILABLE} onRetry={() => void settings.refetch()} /> : null}
            {!settings.data && !settings.isError ? (
              <p role="status" className="font-mono text-[11px] text-faint">Loading settings…</p>
            ) : null}
            <div className="divide-y divide-border-soft">
              {rows
                .filter((setting) => !drawnElsewhere(setting.name, lane))
                .map((setting) => (
                  // A box half typed for one lane is not carried to another.
                  <Fragment key={`${lane ?? ""} ${setting.name}`}>
                    <SettingRow
                      setting={setting}
                      inherited={lane ? settings.data?.workflow.find((each) => each.name === setting.name) : undefined}
                      place={place}
                    />
                    {setting.type === "agent" ? <WorkflowCredentialField agent={setting} place={place} /> : null}
                  </Fragment>
                ))}
            </div>
          </div>
        </section>
        {place.owned ? (
          <p className="px-1 text-xs text-muted">
            When your workflow is refined or an eval is made for it, the agents&apos; sessions can also be kept for the
            admins of {SITE_NAME}, who use them to improve refinement. They can hold parts of your traces and your
            repository, and are deleted together with your workflow.
          </p>
        ) : null}
        {/* A form half typed for one lane is not carried to another. */}
        <WorkflowDatabase key={lane ?? ""} place={place} />
      </div>
    </div>
  );
}
