import { UiLabTaskInspector } from "@/app/(app)/ui-lab/tasks/[id]/ui-lab-task-inspector";

export default async function TaskInspectPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <UiLabTaskInspector taskId={id} />;
}
