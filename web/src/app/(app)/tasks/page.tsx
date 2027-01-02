import type { Metadata } from "next";
import { redirect } from "next/navigation";

import { TASKS_SECTIONS, tasksSectionFrom, tasksSectionHref } from "./tasks-sections";
import { TasksSurface } from "./tasks-surface";

/** Emit the active Hub section label as the browser tab title. */
export async function generateMetadata({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}): Promise<Metadata> {
  const section = tasksSectionFrom((await searchParams).section);
  const label = TASKS_SECTIONS.find(/** Match the resolved Hub section metadata. */ (item) => item.id === section)?.label;
  return { title: label ?? "Hub" };
}

/** Render Hub with the sidebar section and category tab requested in the URL. */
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
