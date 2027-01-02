import type { Metadata } from "next";

import { canonicalUuid } from "../../../../workflows/workflow-addresses";
import { WorkflowRunView } from "../../../../workflows/[workflowId]/runs/[runId]/workflow-run";

export const metadata: Metadata = { title: "Collected run" };

/** One run collected of somebody's refinement job, for the admins. */
export default async function CollectedRunPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string; runId: string }>;
  searchParams: Promise<{ session?: string }>;
}) {
  const [{ workflowId, runId }, { session }] = await Promise.all([params, searchParams]);
  return (
    <WorkflowRunView
      workflowId={canonicalUuid(workflowId)}
      runId={canonicalUuid(runId)}
      initialSessionId={session}
      collected
    />
  );
}
