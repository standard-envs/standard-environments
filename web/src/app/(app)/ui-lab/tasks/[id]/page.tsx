import { UiLabTaskInspector } from "./ui-lab-task-inspector";

export default async function UiLabTaskInspectorPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <UiLabTaskInspector taskId={id} />;
}
