import { Failure } from "@/components/workflow-refinement";

import { WorkflowSettingsView } from "./workflow-settings";

/** Leading or trailing whitespace matching Python's `str.strip()` (`clean_lane` in `workflow_names.py`). */
const EDGE_WHITESPACE = /^[\p{White_Space}\u001c-\u001f]+|[\p{White_Space}\u001c-\u001f]+$/gu;

/** Resolve `?lane=` to workflow scope (`undefined`), a trimmed lane name, or invalid. */
function resolveSettingsLane(
  lane: string | string[] | undefined,
): { valid: true; lane: string | undefined } | { valid: false } {
  if (lane === undefined || lane === "") return { valid: true, lane: undefined };
  if (Array.isArray(lane)) return { valid: false };
  const canonical = lane.replace(EDGE_WHITESPACE, "");
  return canonical ? { valid: true, lane: canonical } : { valid: false };
}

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
  return <WorkflowSettingsView workflowId={workflowId} lane={resolved.lane} />;
}
