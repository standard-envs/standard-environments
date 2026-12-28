import { TasksNavShell } from "../../tasks-nav-shell";
import { TraceGroupView } from "./trace-group";

/** One uploaded trace group's lanes, each played in the trajectory viewer inside the Evaluations rail. */
export default async function TraceGroupPage({
  params,
}: {
  params: Promise<{ groupId: string }>;
}) {
  const { groupId } = await params;
  return (
    <TasksNavShell section="workflows" scroll={false}>
      <TraceGroupView groupId={groupId} />
    </TasksNavShell>
  );
}
