import { WorkflowLaneView } from "./lane-page";

// Review note (local review, shown invalid): Next.js 16.4.6 delivers `params.lane` percent-encoded
// on both client navigation and direct SSR reloads (`/lanes/a%2520b` -> `a%20b`, `/lanes/a%20b` ->
// `a b`, `/lanes/control%2Fplane` -> `control/plane`), so one decode here is required.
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
