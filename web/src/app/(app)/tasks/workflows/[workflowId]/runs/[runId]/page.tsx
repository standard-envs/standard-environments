import type { Metadata } from "next";

import { canonicalUuid } from "../../../workflow-addresses";
import { WorkflowRunView } from "./workflow-run";

export const metadata: Metadata = { title: "Workflow run" };

/** One workflow run's live page, showing its sessions and the selected lane. */
export default async function WorkflowRunPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string; runId: string }>;
  searchParams: Promise<{ session?: string }>;
}) {
  const [{ workflowId, runId }, { session }] = await Promise.all([
    params,
    searchParams,
  ]);
  return (
    <WorkflowRunView
      workflowId={canonicalUuid(workflowId)}
      runId={canonicalUuid(runId)}
      initialSessionId={session}
    />
  );
}
