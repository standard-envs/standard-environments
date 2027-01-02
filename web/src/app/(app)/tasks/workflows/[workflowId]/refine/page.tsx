import type { Metadata } from "next";

import { canonicalUuid } from "../../workflow-addresses";
import { RefineFormView } from "./refine-form";

export const metadata: Metadata = { title: "Refine workflow" };

/** The page that starts a custom refinement of one workflow. */
export default async function RefinePage({ params }: { params: Promise<{ workflowId: string }> }) {
  const { workflowId } = await params;
  return <RefineFormView workflowId={canonicalUuid(workflowId)} draftWorkflowId={workflowId} />;
}
