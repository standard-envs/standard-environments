import { redirect } from "next/navigation";

import { tasksSectionFrom, tasksSectionHref } from "./tasks-sections";
import { TasksSurface } from "./tasks-surface";

/** Render Hub with the sidebar section, category tab, and optional EDD query params. */
export default async function TasksPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string; tab?: string; board?: string; view?: string }>;
}) {
  const params = await searchParams;
  if (params.section === "refinement-sessions") {
    redirect(tasksSectionHref("refinements"));
  }
  return (
    <TasksSurface
      section={tasksSectionFrom(params.section)}
      tab={params.tab}
      board={params.board}
      view={params.view}
    />
  );
}
