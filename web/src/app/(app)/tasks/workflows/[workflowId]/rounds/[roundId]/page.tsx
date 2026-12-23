import { PlanPageView } from "./plan-page";

/** The page of one refinement round's plan. */
export default async function PlanPage({ params }: { params: Promise<{ workflowId: string; roundId: string }> }) {
  const { workflowId, roundId } = await params;
  return <PlanPageView workflowId={workflowId} roundId={roundId} />;
}
