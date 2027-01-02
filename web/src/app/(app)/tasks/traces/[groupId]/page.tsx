import type { Metadata } from "next";

import { TraceGroupView } from "./trace-group";

export const metadata: Metadata = { title: "Trace group" };

/** One uploaded trace group's lanes, each played in the trajectory viewer inside the persistent shell. */
export default async function TraceGroupPage({
  params,
}: {
  params: Promise<{ groupId: string }>;
}) {
  const { groupId } = await params;
  return (
    <div className="h-full min-h-0 min-w-0 overflow-clip">
      <TraceGroupView groupId={groupId} />
    </div>
  );
}
