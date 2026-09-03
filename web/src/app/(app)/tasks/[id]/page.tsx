import { Workbench } from "./workbench";

export default async function TaskWorkbenchPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ job?: string | string[] }>;
}) {
  const { id } = await params;
  const { job } = await searchParams;
  return <Workbench taskId={id} initialJobId={typeof job === "string" ? job : undefined} />;
}
