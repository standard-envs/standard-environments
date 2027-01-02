import type { Metadata } from "next";

import { canonicalUuid, REFINEMENTS_PLAN_SOURCE } from "../../../workflow-addresses";
import { PlanPageView } from "./plan-page";

export const metadata: Metadata = { title: "Round plan" };

/** The page of one refinement round's plan. */
export default async function PlanPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string; roundId: string }>;
  searchParams: Promise<{ from?: string | string[] }>;
}) {
  const [{ workflowId, roundId }, { from }] = await Promise.all([params, searchParams]);
  return <PlanPageView workflowId={canonicalUuid(workflowId)} roundId={roundId} fromRefinements={from === REFINEMENTS_PLAN_SOURCE} />;
}
