import type { Metadata } from "next";

import { Failure } from "@/components/workflow-refinement";

import { canonicalUuid } from "../../workflow-addresses";
import { resolveSettingsLane } from "../../workflow-lane-name";
import { WorkflowSettingsView } from "./workflow-settings";

export const metadata: Metadata = { title: "Workflow settings" };

/** The loop settings of one workflow, or with `?lane=` of one of its lanes. */
export default async function WorkflowSettingsPage({ params, searchParams }: {
  params: Promise<{ workflowId: string }>;
  searchParams: Promise<{ lane?: string | string[] }>;
}) {
  const [{ workflowId }, { lane }] = await Promise.all([params, searchParams]);
  const resolved = resolveSettingsLane(lane);
  if (!resolved.valid) {
    return (
      <div className="h-full overflow-y-auto">
        <div className="p-6">
          <Failure text="This page was not found." />
        </div>
      </div>
    );
  }
  return <WorkflowSettingsView workflowId={canonicalUuid(workflowId)} lane={resolved.lane} />;
}
