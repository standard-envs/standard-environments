import type { Metadata } from "next";

import { WorkflowPageView } from "./workflow-page";

/** Distinguish the workflow event log from the main workflow view. */
export async function generateMetadata({
  searchParams,
}: {
  searchParams: Promise<{ view?: string }>;
}): Promise<Metadata> {
  return { title: (await searchParams).view === "log" ? "Workflow log" : "Workflow" };
}

/** One workflow's page: its finished runs, or with `?view=log` the log of their end events. */
export default async function WorkflowPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string }>;
  searchParams: Promise<{ view?: string }>;
}) {
  const [{ workflowId }, { view }] = await Promise.all([params, searchParams]);
  return <WorkflowPageView workflowId={workflowId} log={view === "log"} />;
}
