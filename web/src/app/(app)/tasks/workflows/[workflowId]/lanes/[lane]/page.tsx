import { WorkflowLaneView } from "./lane-page";

/** Decode a URL path segment safely, falling back to the raw value if malformed. */
function decodeLane(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

/** Level 3: one lane's runs, newest first. */
export default async function WorkflowLanePage({
  params,
}: {
  params: Promise<{ workflowId: string; lane: string }>;
}) {
  const { workflowId, lane } = await params;
  return <WorkflowLaneView workflowId={workflowId} lane={decodeLane(lane)} />;
}
