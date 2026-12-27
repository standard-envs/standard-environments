import { canonicalUuid } from "../../../../workflow-addresses";
import { EvalFormView } from "./eval-form";

/** The page that starts an eval of one refinement round. */
export default async function EvalFormPage({ params }: { params: Promise<{ workflowId: string; roundId: string }> }) {
  const { workflowId, roundId } = await params;
  return <EvalFormView workflowId={canonicalUuid(workflowId)} draftWorkflowId={workflowId} roundId={roundId} />;
}
