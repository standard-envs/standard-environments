import { WorkflowRunView } from "../../../../workflows/[workflowId]/runs/[runId]/workflow-run";

/** One run collected of somebody's refinement job, for the admins. */
export default async function CollectedRunPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string; runId: string }>;
  searchParams: Promise<{ session?: string }>;
}) {
  const [{ workflowId, runId }, { session }] = await Promise.all([params, searchParams]);
  return <WorkflowRunView workflowId={workflowId} runId={runId} initialSessionId={session} collected />;
}
