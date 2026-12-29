import { canonicalUuid } from "../../../../workflow-addresses";
import { EvalFormView } from "./eval-form";

/** The page that starts an eval of one refinement round. */
export default async function EvalFormPage({ params, searchParams }: {
  params: Promise<{ workflowId: string; roundId: string }>;
  searchParams?: Promise<{ variation?: string | string[] }>;
}) {
  const { workflowId, roundId } = await params;
  const variation = (await searchParams)?.variation;
  return (
    <EvalFormView
      workflowId={canonicalUuid(workflowId)}
      draftWorkflowId={workflowId}
      roundId={roundId}
      variation={Array.isArray(variation) ? "" : variation}
    />
  );
}
