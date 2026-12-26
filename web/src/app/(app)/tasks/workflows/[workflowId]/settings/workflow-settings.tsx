"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { LoopSettingsCard } from "@/components/loop-settings";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import { fetchTraceFolder, traceKeys } from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { tasksSectionHref } from "../../../tasks-sections";
import { workflowHref, workflowSettingsHref } from "../../workflow-addresses";

/** Standalone Loop settings page of a workflow, or of *lane*; mounts the card directly until levels 2 and 3 land. */
export function WorkflowSettingsView({ workflowId, lane }: { workflowId: string; lane?: string }) {
  const { identity } = useIdentity();
  const key = traceKeys.folder(identity.userId, workflowId);
  const folder = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolder(workflowId, signal) });
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  useFollowPlugins(folder.data?.owner_id === identity.userId);
  const retry = () => void folder.refetch();
  const scroller = (page: ReactNode) => <div className="h-full overflow-y-auto">{page}</div>;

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
  const failed = folder.isError ? <Failure text="Could not load this workflow." onRetry={retry} /> : null;
  return scroller(
    <div className="mx-auto w-full max-w-4xl">
      <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
        <Link className="button-secondary" href={tasksSectionHref("workflows")}>
          Workflows
        </Link>
        <h1 className="min-w-0 break-words text-[15px] font-medium">
          <Link href={workflowHref(workflowId)}>{folder.data.name}</Link>
        </h1>
        {lane ? (
          <Link className="button-secondary ml-auto" href={workflowSettingsHref(workflowId)}>
            Workflow&apos;s settings
          </Link>
        ) : null}
      </header>
      <div className="space-y-3 p-4">
        {failed}
        <LoopSettingsCard folder={folder.data} userId={identity.userId} lane={lane} />
      </div>
    </div>,
  );
}
