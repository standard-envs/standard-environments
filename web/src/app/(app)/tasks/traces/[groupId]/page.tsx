import { TraceGroupView } from "./trace-group";

/** One uploaded trace group's lanes, each played in the trajectory viewer. */
export default async function TraceGroupPage({
  params,
}: {
  params: Promise<{ groupId: string }>;
}) {
  const { groupId } = await params;
  return <TraceGroupView groupId={groupId} />;
}
