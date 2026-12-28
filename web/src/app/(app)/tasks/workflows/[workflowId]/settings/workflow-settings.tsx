"use client";

import Link from "next/link";

import { LoopSettingsCard } from "@/components/loop-settings";
import { WorkflowCrumbs } from "@/components/workflow-crumbs";

import { tasksSectionHref } from "../../../tasks-sections";
import { workflowHref, workflowLaneHref, workflowSettingsHref } from "../../workflow-addresses";
import { WorkflowFolder } from "../workflow-page";

/** Standalone Loop settings page of a workflow, or of *lane*. */
export function WorkflowSettingsView({ workflowId, lane }: { workflowId: string; lane?: string }) {
  return (
    <WorkflowFolder workflowId={workflowId} requireRefinement={false}>
      {(folder, userId, failed) => (
        <div className="mx-auto w-full max-w-4xl">
          <header className="space-y-1.5 border-b border-border px-4 py-3">
            <WorkflowCrumbs
              items={
                lane
                  ? [
                      { label: "Workflows", href: tasksSectionHref("workflows") },
                      { label: folder.name, href: workflowHref(workflowId) },
                      { label: lane, href: workflowLaneHref(workflowId, lane) },
                    ]
                  : [
                      { label: "Workflows", href: tasksSectionHref("workflows") },
                      { label: folder.name, href: workflowHref(workflowId) },
                    ]
              }
            />
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="min-w-0 break-words text-[15px] font-medium">Loop settings</h1>
              {lane ? (
                <Link className="button-secondary ml-auto" href={workflowSettingsHref(workflowId)}>
                  Workflow&apos;s settings
                </Link>
              ) : null}
            </div>
          </header>
          <div className="space-y-3 p-4">
            {failed}
            <LoopSettingsCard folder={folder} userId={userId} lane={lane} defaultOpen />
          </div>
        </div>
      )}
    </WorkflowFolder>
  );
}
