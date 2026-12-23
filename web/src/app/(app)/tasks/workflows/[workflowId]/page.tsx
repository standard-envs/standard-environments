import { WorkflowPageView } from "./workflow-page";

/** One workflow's page: its finished runs, their rounds and each round's steps. */
export default async function WorkflowPage({ params }: { params: Promise<{ workflowId: string }> }) {
  const { workflowId } = await params;
  return <WorkflowPageView workflowId={workflowId} />;
}
