import { Workbench } from "./workbench";

/** The task workbench; `?job=` opens that run and `?toml=1` opens the task.toml panel. */
export default async function TaskWorkbenchPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ job?: string | string[]; toml?: string | string[] }>;
}) {
  const { id } = await params;
  const { job, toml } = await searchParams;
  return (
    <Workbench
      taskId={id}
      initialJobId={typeof job === "string" ? job : undefined}
      initialTomlOpen={toml === "1"}
    />
  );
}
