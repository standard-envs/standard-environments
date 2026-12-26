"use client";

import Link from "next/link";

import { LoopSettingsCard } from "@/components/loop-settings";

import { tasksSectionHref } from "../../../tasks-sections";
import { workflowHref, workflowSettingsHref } from "../../workflow-addresses";
import { WorkflowFolder } from "../workflow-page";

/** Standalone Loop settings page of a workflow, or of *lane*. */
export function WorkflowSettingsView({ workflowId, lane }: { workflowId: string; lane?: string }) {
  return (
    <WorkflowFolder workflowId={workflowId}>
      {(folder, userId, failed) => (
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
            <LoopSettingsCard folder={folder} userId={userId} lane={lane} />
          </div>
        </div>
      )}
    </WorkflowFolder>
  );
}
