import { TaskInspector } from "./task-inspector";

export default async function TaskInspectPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ file?: string }>;
}) {
  const { id } = await params;
  return <TaskInspector taskId={id} initialFile={(await searchParams).file} />;
}
