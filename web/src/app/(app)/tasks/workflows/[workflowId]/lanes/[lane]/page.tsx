import type { Metadata } from "next";

import { Failure } from "@/components/workflow-refinement";

import { canonicalUuid } from "../../../workflow-addresses";
import { resolvePathLane } from "../../../workflow-lane-name";
import { WorkflowLaneView } from "./lane-page";

export const metadata: Metadata = { title: "Workflow lane" };

// Review note (local review, shown invalid): Next.js 16.4.6 delivers `params.lane` percent-encoded
// on both client navigation and direct SSR reloads (`/lanes/a%2520b` -> `a%20b`, `/lanes/a%20b` ->
// `a b`, `/lanes/control%2Fplane` -> `control/plane`), so one decode here is required.
/** Level 3: one lane's runs, newest first. */
export default async function WorkflowLanePage({
  params,
}: {
  params: Promise<{ workflowId: string; lane: string }>;
}) {
  const { workflowId, lane } = await params;
  const canonical = resolvePathLane(lane);
  if (canonical === null) {
    return (
      <div className="h-full overflow-y-auto">
        <div className="p-6">
          <Failure text="This page was not found." />
        </div>
      </div>
    );
  }
  return <WorkflowLaneView workflowId={canonicalUuid(workflowId)} lane={canonical} />;
}
