import { Workbench } from "./workbench";

export default async function TaskWorkbenchPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <Workbench taskId={id} />;
}
