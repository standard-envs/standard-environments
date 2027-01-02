import type { Metadata } from "next";

import { canonicalUuid } from "../../../../workflow-addresses";
import { EvalFormView } from "./eval-form";

export const metadata: Metadata = { title: "Round eval" };

/** The page that starts an eval of one refinement round, or builds from a saved map. */
export default async function EvalFormPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string; roundId: string }>;
  searchParams?: Promise<{ variation?: string | string[]; map?: string | string[] }>;
}) {
  const [{ workflowId, roundId }, query] = await Promise.all([params, searchParams]);
  const variation = query?.variation;
  const rawMap = query?.map;
  let mapEvalId: string | undefined;
  if (rawMap !== undefined) {
    mapEvalId = typeof rawMap === "string" && rawMap.trim() ? rawMap.trim() : "";
  }
  return (
    <EvalFormView
      workflowId={canonicalUuid(workflowId)}
      draftWorkflowId={workflowId}
      roundId={roundId}
      variation={Array.isArray(variation) ? "" : variation}
      mapEvalId={mapEvalId}
    />
  );
}
