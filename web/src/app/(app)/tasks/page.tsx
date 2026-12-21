import { tasksSectionFrom } from "./tasks-sections";
import { TasksSurface } from "./tasks-surface";

/** Render Evaluations with the sidebar section and category tab requested in the URL. */
export default async function TasksPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string; tab?: string }>;
}) {
  const params = await searchParams;
  return <TasksSurface section={tasksSectionFrom(params.section)} tab={params.tab} />;
}
