import type { Metadata } from "next";

import { isTaskSection } from "@/lib/task-links";

import { Workbench } from "./workbench";

export const metadata: Metadata = { title: "Task" };

/** Opens a task workspace and restores linked runs, analysis reports, files, or sections. */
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
    analysis?: string | string[];
    analysisTrial?: string | string[];
  }>;
}) {
  const { id } = await params;
  const { job, toml, view, file, analysis, analysisTrial } = await searchParams;
  const section = typeof view === "string" && isTaskSection(view) ? view : undefined;
  const linkedAnalysis = typeof analysis === "string" && analysis.length > 0
    && typeof analysisTrial === "string" && analysisTrial.length > 0;
  return (
    <Workbench
      taskId={id}
      initialJobId={typeof job === "string" ? job : undefined}
      initialTomlOpen={toml === "1"}
      initialView={linkedAnalysis ? "runs" : section}
      initialFile={typeof file === "string" ? file : undefined}
    />
  );
}
