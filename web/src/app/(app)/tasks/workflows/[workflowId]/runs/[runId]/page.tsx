import { WorkflowRunView } from "./workflow-run";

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
      workflowId={workflowId}
      runId={runId}
      initialSessionId={session}
    />
  );
}
