import { TaskInspector } from "./task-inspector";

export default async function TaskInspectPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <TaskInspector taskId={id} />;
}
