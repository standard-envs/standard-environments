import { isTaskSection } from "@/lib/task-links";

import { Workbench } from "./workbench";

/** The task page; `?job=` opens that run, `?toml=1` the task.toml panel, `?view=` and `?file=` a section. */
export default async function TaskWorkbenchPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{
    job?: string | string[];
    toml?: string | string[];
    view?: string | string[];
    file?: string | string[];
  }>;
}) {
  const { id } = await params;
  const { job, toml, view, file } = await searchParams;
  return (
    <Workbench
      taskId={id}
      initialJobId={typeof job === "string" ? job : undefined}
      initialTomlOpen={toml === "1"}
      initialView={typeof view === "string" && isTaskSection(view) ? view : undefined}
      initialFile={typeof file === "string" ? file : undefined}
    />
  );
}
