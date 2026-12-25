import { redirect } from "next/navigation";

import { tasksSectionFrom, tasksSectionHref } from "./tasks-sections";
import { TasksSurface } from "./tasks-surface";

/** Render Evaluations with the sidebar section and category tab requested in the URL. */
export default async function TasksPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string; tab?: string }>;
}) {
  const params = await searchParams;
  if (params.section === "refinement-sessions") {
    redirect(tasksSectionHref("refinements"));
  }
  return <TasksSurface section={tasksSectionFrom(params.section)} tab={params.tab} />;
}
